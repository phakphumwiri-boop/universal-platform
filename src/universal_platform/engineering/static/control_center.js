(() => {
  "use strict";

  const byId = (id) => document.getElementById(id);
  const shell = byId("app-shell");
  const navigationToggle = byId("navigation-toggle");
  const themeToggle = byId("theme-toggle");
  const settingsState = byId("settings-state");
  const settingsDetail = byId("settings-detail");
  const settingsTheme = byId("settings-theme");
  const settingsPageSize = byId("settings-page-size");
  const settingsSaveButton = byId("settings-save");
  const settingsReloadButton = byId("settings-reload");
  const settingsHistory = byId("settings-history");
  const diagnosticsState = byId("diagnostics-state");
  const diagnosticsDetail = byId("diagnostics-detail");
  const diagnosticsRefreshButton = byId("diagnostics-refresh");
  const diagnosticsComponents = byId("diagnostics-components");
  const activityList = byId("activity-list");
  const tokenInput = byId("service-token");
  const serviceState = byId("service-state");
  const serviceDetail = byId("service-detail");
  const checkButton = byId("check-service");
  const clearButton = byId("clear-token");
  const platformState = byId("platform-overall-state");
  const platformDetail = byId("platform-status-detail");
  const platformComponents = byId("platform-components");
  const appsState = byId("apps-state");
  const appsDetail = byId("apps-detail");
  const appList = byId("app-list");
  const workspaceState = byId("workspace-state");
  const workspaceDetail = byId("workspace-detail");
  const workspaceList = byId("workspace-list");
  const workspaceEditor = byId("workspace-editor");
  const workspaceCreateButton = byId("workspace-create");
  const workspaceSaveButton = byId("workspace-save");
  const workspaceReloadButton = byId("workspace-reload");
  const workspaceMoreButton = byId("workspace-load-more");
  let activeToken = null;
  let selectedWorkspace = null;
  let workspaceOffset = 0;
  let workspaceHasMore = false;
  let creatingWorkspace = false;
  let savingWorkspace = false;
  let loadingWorkspaceId = null;
  let workspaceLoadSequence = 0;
  let workspacePageSize = 100;
  let settingsLoaded = false;
  let settingsSaving = false;
  let settingsRevisions = Object.create(null);
  let settingsValues = Object.create(null);
  const catalogueState = byId("catalog-state");
  const moduleList = byId("module-list");
  const toolList = byId("tool-list");
  const functionList = byId("function-list");

  function setServiceState(kind, label, detail) {
    serviceState.className = "status-pill " + kind;
    serviceState.textContent = label;
    serviceDetail.textContent = detail;
  }

  function setPlatformState(kind, label, detail, components = []) {
    platformState.className = "status-pill " + kind;
    platformState.textContent = label;
    platformDetail.textContent = detail;
    platformComponents.replaceChildren();

    for (const component of components) {
      const item = document.createElement("li");
      item.className = "component-row";
      item.dataset.componentId = component.id;
      const heading = document.createElement("strong");
      heading.textContent = component.id;
      const status = document.createElement("span");
      status.className = "component-status " + component.status.toLowerCase();
      status.textContent = component.status;
      const explanation = document.createElement("p");
      explanation.textContent = component.evidence || component.reason || "No additional evidence was supplied.";
      item.append(heading, status, explanation);
      platformComponents.append(item);
    }
  }

  function setWorkspaceState(kind, label, detail) {
    workspaceState.className = "status-pill " + kind;
    workspaceState.textContent = label;
    workspaceDetail.textContent = detail;
  }

  function setSettingsState(kind, label, detail) {
    settingsState.className = "status-pill " + kind;
    settingsState.textContent = label;
    settingsDetail.textContent = detail;
  }

  function setDiagnosticsState(kind, label, detail) {
    diagnosticsState.className = "status-pill " + kind;
    diagnosticsState.textContent = label;
    diagnosticsDetail.textContent = detail;
  }

  function clearDiagnosticsState() {
    diagnosticsRefreshButton.disabled = true;
    diagnosticsComponents.replaceChildren();
    activityList.replaceChildren();
    const item = document.createElement("li");
    item.className = "empty-state";
    item.textContent = "No activity loaded.";
    activityList.append(item);
    setDiagnosticsState("unknown", "UNKNOWN · Not loaded", "Authenticate with the local host to load diagnostic evidence and recent activity.");
  }

  function renderDiagnosticsComponents(components) {
    diagnosticsComponents.replaceChildren();
    for (const component of components) {
      const card = document.createElement("article");
      card.className = "diagnostic-card";
      const heading = document.createElement("div");
      heading.className = "diagnostic-card-heading";
      const name = document.createElement("strong");
      name.textContent = component.id;
      const status = document.createElement("span");
      const statusValue = String(component.status || "UNKNOWN").toUpperCase();
      status.className = "diagnostic-status " + statusValue.toLowerCase();
      status.textContent = statusValue;
      heading.append(name, status);
      const detail = document.createElement("p");
      detail.textContent = component.evidence || component.reason || "No diagnostic evidence is available.";
      card.append(heading, detail);
      diagnosticsComponents.append(card);
    }
  }

  function renderActivityEvents(events) {
    activityList.replaceChildren();
    if (!events.length) {
      const item = document.createElement("li");
      item.className = "empty-state";
      item.textContent = "No recorded activity is available.";
      activityList.append(item);
      return;
    }
    for (const event of events) {
      const item = document.createElement("li");
      const title = document.createElement("span");
      title.className = "activity-event-title";
      title.textContent = String(event.event || "EVENT") + " · " + String(event.timestamp || "");
      const detail = document.createElement("span");
      detail.className = "activity-event-detail";
      detail.textContent = String(event.method || "") + " " + String(event.path || "") +
        " · " + String(event.status ?? "—") + " · " + String(event.outcome ?? "—");
      item.append(title, detail);
      activityList.append(item);
    }
  }

  function applyTheme(theme) {
    const light = theme === "light";
    if (light) document.documentElement.dataset.theme = "light";
    else delete document.documentElement.dataset.theme;
    themeToggle.setAttribute("aria-pressed", String(light));
    themeToggle.textContent = light ? "Use dark theme" : "Use light theme";
  }

  function updateSettingsDirtyState() {
    if (!settingsLoaded || settingsSaving) {
      settingsSaveButton.disabled = true;
      return;
    }
    const pageSize = Number(settingsPageSize.value);
    const validPageSize = Number.isInteger(pageSize) && pageSize >= 10 && pageSize <= 200;
    const dirty = settingsTheme.value !== settingsValues["control_center.theme"] ||
      pageSize !== settingsValues["control_center.workspace_page_size"];
    settingsSaveButton.disabled = !dirty || !validPageSize;
    if (!validPageSize) {
      setSettingsState("unknown", "PENDING · Invalid page size", "Enter a whole number between 10 and 200.");
    } else if (dirty) {
      setSettingsState("unknown", "PENDING · Unsaved changes", "Save the changed settings to persist them on this local host.");
    } else {
      setSettingsState("ready", "READY · Settings loaded", "Typed settings are stored locally. Secret settings remain unsupported until an OS-backed secret provider is configured.");
    }
  }

  function clearSettingsState() {
    settingsLoaded = false;
    settingsSaving = false;
    settingsRevisions = Object.create(null);
    settingsValues = Object.create(null);
    workspacePageSize = 100;
    settingsTheme.disabled = true;
    settingsPageSize.disabled = true;
    settingsSaveButton.disabled = true;
    settingsReloadButton.disabled = true;
    settingsPageSize.value = "50";
    settingsHistory.replaceChildren();
    setSettingsState("unknown", "UNKNOWN · Not loaded", "Authenticate with the local host to read typed settings.");
  }

  function setCatalogueState(kind, label, detail) {
    catalogueState.className = "status-pill " + kind;
    catalogueState.textContent = label;
    catalogueState.setAttribute("aria-label", detail);
  }

  function appendCatalogueEmpty(list, message) {
    const item = document.createElement("li");
    item.className = "catalog-empty";
    item.textContent = message;
    list.append(item);
  }

  function renderCatalogue(modules, functions, tools) {
    moduleList.replaceChildren();
    functionList.replaceChildren();
    toolList.replaceChildren();

    if (modules.length === 0) appendCatalogueEmpty(moduleList, "No modules are registered on this host.");
    for (const module of modules) {
      const item = document.createElement("li");
      item.className = "catalog-item";
      item.dataset.moduleId = module.module_id;
      const heading = document.createElement("strong");
      heading.textContent = module.module_id;
      const metadata = document.createElement("p");
      metadata.textContent = module.domain + " · v" + module.version + " · " + module.maturity;
      const registration = document.createElement("p");
      registration.className = "catalog-status";
      registration.textContent = module.registration_status + " · " + module.execution_status.replaceAll("_", " ");
      const operations = document.createElement("p");
      operations.className = "catalog-note";
      operations.textContent = "Operations: " + module.operations.map((operation) => operation.operation_id).join(", ");
      item.append(heading, metadata, registration, operations);
      moduleList.append(item);
    }

    if (functions.length === 0) appendCatalogueEmpty(functionList, "No module operations are registered.");
    for (const entry of functions) {
      const item = document.createElement("li");
      item.className = "catalog-item";
      item.dataset.functionId = entry.function_id;
      const heading = document.createElement("strong");
      heading.textContent = entry.function_id;
      const metadata = document.createElement("p");
      metadata.textContent = entry.domain + " · " + entry.operation.execution_kind + " · module v" + entry.module_version;
      const permissions = document.createElement("p");
      permissions.className = "catalog-note";
      permissions.textContent = "Required permissions: " +
        (entry.operation.required_permissions.length ? entry.operation.required_permissions.join(", ") : "none declared");
      const execution = document.createElement("p");
      execution.className = "catalog-status";
      execution.textContent = entry.registration_status + " · " + entry.execution_status.replaceAll("_", " ");
      const note = document.createElement("p");
      note.className = "catalog-note";
      note.textContent = "No execution action is available from the catalogue.";
      item.append(heading, metadata, permissions, execution, note);
      functionList.append(item);
    }

    if (tools.length === 0) {
      appendCatalogueEmpty(toolList, "UNKNOWN · No separately governed tool registry is configured on this host.");
    } else {
      for (const tool of tools) {
        const item = document.createElement("li");
        item.className = "catalog-item";
        const heading = document.createElement("strong");
        heading.textContent = tool.tool_id;
        const detail = document.createElement("p");
        detail.textContent = tool.description || "No description supplied.";
        item.append(heading, detail);
        toolList.append(item);
      }
    }
  }

  async function loadCatalogue(token = activeToken) {
    if (!token) {
      setCatalogueState("unknown", "UNKNOWN · Authentication required", "Authenticate to read the local module catalogue.");
      return;
    }
    setCatalogueState("unknown", "PENDING · Loading catalogue", "Reading registered module metadata from the authenticated local host.");
    try {
      const [moduleResult, functionResult, toolResult] = await Promise.all([
        requestJson("/v1/modules", "GET", token),
        requestJson("/v1/functions", "GET", token),
        requestJson("/v1/tools", "GET", token)
      ]);
      for (const result of [moduleResult, functionResult, toolResult]) {
        if (!result.response.ok) {
          const message = result.payload?.error?.message || "The capability catalogue request failed.";
          setCatalogueState("failed", "FAIL · HTTP " + result.response.status, message);
          return;
        }
      }
      const modules = moduleResult.payload.modules;
      const functions = functionResult.payload.functions;
      const tools = toolResult.payload.tools;
      const validModules = moduleResult.payload.schema_version === "1.0" &&
        Array.isArray(modules) && modules.every((item) => item &&
          typeof item.module_id === "string" && typeof item.version === "string" &&
          typeof item.domain === "string" && typeof item.maturity === "string" &&
          item.registration_status === "REGISTERED" &&
          item.execution_status === "NOT_ENABLED_BY_CATALOGUE" &&
          Array.isArray(item.operations));
      const validFunctions = functionResult.payload.schema_version === "1.0" &&
        Array.isArray(functions) && functions.every((item) => item &&
          typeof item.function_id === "string" && typeof item.module_id === "string" &&
          item.operation && Array.isArray(item.operation.required_permissions) &&
          item.execution_status === "NOT_ENABLED_BY_CATALOGUE");
      const validTools = toolResult.payload.schema_version === "1.0" &&
        Array.isArray(tools) && toolResult.payload.status === "UNKNOWN";
      if (!validModules || !validFunctions || !validTools) {
        setCatalogueState("unknown", "UNKNOWN · Invalid catalogue response", "The host returned data outside the supported metadata contract.");
        return;
      }
      renderCatalogue(modules, functions, tools);
      setCatalogueState(
        "unknown",
        "REGISTERED · " + modules.length + " module · " + functions.length + " function",
        "Metadata is registered. This does not grant permissions or establish execution readiness. Tool availability remains UNKNOWN."
      );
    } catch (_error) {
      setCatalogueState("failed", "FAIL · Catalogue request error", "The authenticated module and function catalogue could not be reached.");
    }
  }

  function setAppsState(kind, label, detail) {
    appsState.className = "status-pill " + kind;
    appsState.textContent = label;
    appsDetail.textContent = detail;
  }

  function clearAppsState() {
    appList.replaceChildren();
    const item = document.createElement("li");
    item.className = "empty-state";
    item.textContent = "UNKNOWN · Application registry not loaded.";
    appList.append(item);
    setAppsState("unknown", "UNKNOWN · Not loaded", "Authenticate with the local host to read registered applications and workbench availability.");
  }

  function renderApps(apps) {
    appList.replaceChildren();
    if (apps.length === 0) {
      const empty = document.createElement("li");
      empty.className = "empty-state";
      empty.textContent = "No applications are registered on this host.";
      appList.append(empty);
      return;
    }
    for (const app of apps) {
      const item = document.createElement("li");
      item.className = "component-row";
      item.dataset.appId = app.app_id;

      const heading = document.createElement("strong");
      heading.textContent = app.display_name + " · " + app.workbench;
      const status = document.createElement("span");
      status.className = "component-status " +
        (app.registration_status === "REGISTERED" ? "ready" : "unknown");
      status.textContent = app.registration_status + " · " + app.runtime_status;
      const summary = document.createElement("p");
      summary.textContent = app.summary;
      const metadata = document.createElement("p");
      metadata.textContent = "Implementation: " + app.implementation_status +
        " · Lifecycle: " + app.lifecycle_mode;
      const controls = document.createElement("p");
      controls.className = "catalog-note";
      controls.textContent = app.available_actions.length
        ? "Available lifecycle actions: " + app.available_actions.join(", ")
        : "Lifecycle controls unavailable: " + app.limitations.join(" ");
      item.append(heading, status, summary, metadata, controls);
      appList.append(item);
    }
  }

  async function loadApps(token = activeToken) {
    if (!token) {
      clearAppsState();
      return;
    }
    setAppsState("unknown", "PENDING · Loading registry", "Reading the authenticated application inventory from this local host.");
    try {
      const { response, payload } = await requestJson("/v1/apps", "GET", token);
      if (!response.ok) {
        setAppsState("failed", "FAIL · HTTP " + response.status,
          payload?.error?.message || "The application registry request failed.");
        return;
      }
      const apps = payload.apps;
      const valid = payload.schema_version === "1.0" && Array.isArray(apps) &&
        apps.length === payload.count && Number.isInteger(payload.registered_count) &&
        Number.isInteger(payload.unregistered_count) &&
        apps.every((app) => app && typeof app.app_id === "string" &&
          typeof app.display_name === "string" && typeof app.workbench === "string" &&
          typeof app.registration_status === "string" &&
          typeof app.implementation_status === "string" &&
          typeof app.runtime_status === "string" &&
          Array.isArray(app.available_actions) && Array.isArray(app.limitations));
      if (!valid) {
        setAppsState("unknown", "UNKNOWN · Invalid registry response",
          "The host returned data outside the supported application registry contract.");
        return;
      }
      renderApps(apps);
      setAppsState(payload.registered_count ? "ready" : "unknown",
        "REGISTERED · " + payload.registered_count + " / " + payload.count,
        "The registry is descriptive. Lifecycle actions appear only when a host-authorized adapter is configured; registration does not grant permissions or prove health.");
    } catch (_error) {
      setAppsState("failed", "FAIL · Registry request error",
        "The authenticated application registry could not be reached.");
    }
  }

  async function requestJson(path, method, token, body) {
    const options = {
      method,
      headers: { Authorization: "Bearer " + token },
      credentials: "omit",
      cache: "no-store",
      redirect: "error"
    };
    if (body !== undefined) {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    const response = await fetch(path, options);
    let payload;
    try {
      payload = await response.json();
    } catch (_error) {
      throw new Error("The service returned an invalid JSON response.");
    }
    return { response, payload };
  }

  async function loadSettingsHistory(token) {
    const keys = [
      "control_center.theme",
      "control_center.workspace_page_size"
    ];
    const results = await Promise.all(keys.map((key) =>
      requestJson("/v1/settings/" + encodeURIComponent(key) + "/history", "GET", token)
    ));
    settingsHistory.replaceChildren();
    for (let index = 0; index < results.length; index += 1) {
      const result = results[index];
      if (!result.response.ok || !Array.isArray(result.payload.history)) continue;
      for (const record of result.payload.history.slice(-3).reverse()) {
        const item = document.createElement("li");
        item.textContent = keys[index] + " · r" + record.revision + " · " +
          String(record.value) + " · " + record.updated_at;
        settingsHistory.append(item);
      }
    }
    if (settingsHistory.childElementCount === 0) {
      const item = document.createElement("li");
      item.textContent = "No setting revisions are available.";
      settingsHistory.append(item);
    }
  }

  async function loadDiagnostics(token = activeToken) {
    if (!token) {
      clearDiagnosticsState();
      return;
    }
    diagnosticsRefreshButton.disabled = true;
    setDiagnosticsState("unknown", "PENDING · Refreshing", "Collecting component evidence and verifying recent audit activity.");
    try {
      const [diagnosticsResult, activityResult] = await Promise.all([
        requestJson("/v1/diagnostics", "GET", token),
        requestJson("/v1/activity?limit=25", "GET", token)
      ]);
      if (!diagnosticsResult.response.ok || !Array.isArray(diagnosticsResult.payload.components)) {
        throw new Error(diagnosticsResult.payload?.error?.message || "The diagnostics endpoint returned an invalid response.");
      }
      renderDiagnosticsComponents(diagnosticsResult.payload.components);
      if (activityResult.response.ok && Array.isArray(activityResult.payload.events)) {
        renderActivityEvents(activityResult.payload.events);
      } else {
        renderActivityEvents([]);
        const item = document.createElement("li");
        item.className = "empty-state";
        item.textContent = "Activity history is unavailable; diagnostic components were still loaded.";
        activityList.replaceChildren(item);
      }
      const auditStatus = diagnosticsResult.payload.audit_log?.status || "UNKNOWN";
      const unknownCount = Array.isArray(diagnosticsResult.payload.unknown_components)
        ? diagnosticsResult.payload.unknown_components.length : 0;
      const status = String(diagnosticsResult.payload.status || "UNKNOWN").toUpperCase();
      setDiagnosticsState(
        status.toLowerCase(),
        status + " · Snapshot",
        "Audit history " + auditStatus + "; " + unknownCount +
          " component sources remain UNKNOWN or unsupported. Host metrics and runtime health are not inferred."
      );
    } catch (error) {
      diagnosticsComponents.replaceChildren();
      renderActivityEvents([]);
      const message = error instanceof Error ? error.message : "Diagnostics could not be loaded.";
      setDiagnosticsState("failed", "FAIL · Diagnostics unavailable", message);
    } finally {
      diagnosticsRefreshButton.disabled = !activeToken;
    }
  }

  async function loadSettings(token = activeToken) {
    if (!token) {
      clearSettingsState();
      clearDiagnosticsState();
      return;
    }
    settingsLoaded = false;
    settingsRevisions = Object.create(null);
    settingsValues = Object.create(null);
    workspacePageSize = 100;
    settingsTheme.disabled = true;
    settingsPageSize.disabled = true;
    settingsSaveButton.disabled = true;
    settingsReloadButton.disabled = false;
    settingsHistory.replaceChildren();
    setSettingsState("unknown", "PENDING · Loading settings", "Reading typed settings from the authenticated local settings store.");
    try {
      const { response, payload } = await requestJson("/v1/settings", "GET", token);
      if (!response.ok) {
        settingsTheme.disabled = true;
        settingsPageSize.disabled = true;
        settingsSaveButton.disabled = true;
        settingsReloadButton.disabled = false;
        setSettingsState("unknown", "UNKNOWN · Settings unavailable", payload?.error?.message || "The local settings endpoint is unavailable.");
        return;
      }
      if (payload.schema_version !== "1.0" || !Array.isArray(payload.settings) ||
          payload.secret_settings?.supported !== false) {
        setSettingsState("unknown", "UNKNOWN · Invalid settings response", "The host did not return the supported typed settings contract.");
        return;
      }
      const values = Object.create(null);
      for (const item of payload.settings) {
        if (!item || typeof item.key !== "string" || !Number.isInteger(item.revision) || item.revision < 1) {
          setSettingsState("unknown", "UNKNOWN · Invalid settings response", "A setting record did not match the supported schema.");
          return;
        }
        values[item.key] = item;
      }
      const theme = values["control_center.theme"];
      const pageSize = values["control_center.workspace_page_size"];
      if (!theme || theme.value_type !== "enum" || !Array.isArray(theme.choices) ||
          !theme.choices.includes(theme.value) || !["dark", "light"].includes(theme.value) ||
          !pageSize || pageSize.value_type !== "integer" || !Number.isInteger(pageSize.value) ||
          pageSize.value < 10 || pageSize.value > 200) {
        setSettingsState("unknown", "UNKNOWN · Unsupported settings", "The host settings do not match the Control Center's supported setting definitions.");
        return;
      }
      settingsRevisions = {
        "control_center.theme": theme.revision,
        "control_center.workspace_page_size": pageSize.revision
      };
      settingsValues = {
        "control_center.theme": theme.value,
        "control_center.workspace_page_size": pageSize.value
      };
      workspacePageSize = pageSize.value;
      settingsTheme.value = theme.value;
      settingsPageSize.value = String(pageSize.value);
      settingsTheme.disabled = false;
      settingsPageSize.disabled = false;
      settingsReloadButton.disabled = false;
      settingsLoaded = true;
      applyTheme(theme.value);
      updateSettingsDirtyState();
      setSettingsState("ready", "READY · Settings loaded", "Typed settings are stored locally. Secret settings remain unsupported until an OS-backed secret provider is configured.");
      try {
        await loadSettingsHistory(token);
      } catch (_historyError) {
        const item = document.createElement("li");
        item.textContent = "Settings loaded; revision history could not be read.";
        settingsHistory.replaceChildren(item);
      }
    } catch (_error) {
      settingsLoaded = false;
      settingsTheme.disabled = true;
      settingsPageSize.disabled = true;
      settingsSaveButton.disabled = true;
      settingsReloadButton.disabled = false;
      setSettingsState("failed", "FAIL · Settings request error", "The local settings API could not be reached or returned invalid JSON.");
    }
  }

  async function saveSettings(token = activeToken) {
    if (!token || !settingsLoaded || settingsSaving) return;
    const desired = [
      ["control_center.theme", settingsTheme.value],
      ["control_center.workspace_page_size", Number(settingsPageSize.value)]
    ];
    let saved = false;
    let saveError = null;
    settingsSaving = true;
    settingsSaveButton.disabled = true;
    settingsReloadButton.disabled = true;
    setSettingsState("unknown", "PENDING · Saving settings", "Saving validated values with optimistic revision checks.");
    try {
      for (const [key, value] of desired) {
        if (value === settingsValues[key]) continue;
        const { response, payload } = await requestJson(
          "/v1/settings/" + encodeURIComponent(key),
          "PUT",
          token,
          { value, expected_revision: settingsRevisions[key] }
        );
        if (!response.ok) {
          throw new Error(payload?.error?.message || "A setting update was rejected with HTTP " + response.status + ".");
        }
      }
      await loadSettings(token);
      await loadWorkspaces(token);
      saved = true;
    } catch (error) {
      saveError = error instanceof Error ? error.message : "Settings could not be saved.";
      await loadSettings(token);
    } finally {
      settingsSaving = false;
      settingsReloadButton.disabled = !activeToken;
      updateSettingsDirtyState();
      if (saved) {
        settingsSaveButton.disabled = true;
        setSettingsState("ready", "READY · Settings saved", "The settings were persisted locally and the current workspace list was refreshed.");
      } else if (saveError) {
        settingsSaveButton.disabled = true;
        setSettingsState("failed", "FAIL · Settings save rejected", saveError + " Reloaded the current server values; review them before retrying.");
      }
    }
  }

  async function checkPlatformStatus(token) {
    setPlatformState("unknown", "PENDING · Checking platform", "Requesting the authenticated /v1/platform/status contract.");
    try {
      const { response, payload } = await requestJson("/v1/platform/status", "GET", token);
      if (!response.ok) {
        const message = payload && payload.error && typeof payload.error.message === "string"
          ? payload.error.message : "The platform status request was rejected.";
        setPlatformState("failed", "FAIL · HTTP " + response.status, message);
        return;
      }
      const allowedStatuses = new Set(["READY", "UNKNOWN", "UNSUPPORTED", "FAIL"]);
      const validComponents = Array.isArray(payload.components) && payload.components.every((component) =>
        component && typeof component.id === "string" && component.id.length > 0 &&
        allowedStatuses.has(component.status) &&
        (component.reason === undefined || typeof component.reason === "string") &&
        (component.evidence === undefined || typeof component.evidence === "string")
      );
      if (payload.api_version !== "1.0" || payload.status !== "PARTIAL" || !validComponents ||
          !Array.isArray(payload.limitations) || !payload.limitations.every((item) => typeof item === "string")) {
        setPlatformState("unknown", "UNKNOWN · Unexpected response", "The endpoint responded, but its payload did not match the known platform status contract.");
        return;
      }
      setPlatformState("partial", "PARTIAL · Platform integration", payload.limitations.join(" "), payload.components);
    } catch (_error) {
      setPlatformState("failed", "FAIL · Status request error", "The platform status endpoint could not be reached or returned invalid JSON.");
    }
  }

  function parseMetadata(id) {
    let metadata;
    try {
      metadata = JSON.parse(byId(id).value);
    } catch (_error) {
      throw new Error("Metadata must be valid JSON.");
    }
    if (!metadata || typeof metadata !== "object" || Array.isArray(metadata)) {
      throw new Error("Metadata must be a JSON object.");
    }
    return metadata;
  }

  function renderWorkspaces(records, { append = false } = {}) {
    if (!append) workspaceList.replaceChildren();
    if (records.length === 0 && !append && workspaceOffset === 0) {
      const empty = document.createElement("li");
      empty.className = "workspace-empty";
      empty.textContent = "No workspaces have been created yet.";
      workspaceList.append(empty);
      return;
    }
    for (const record of records) {
      const existing = workspaceList.querySelector('[data-workspace-id="' + CSS.escape(record.workspace_id) + '"]');
      if (existing) existing.closest("li")?.remove();
      const item = document.createElement("li");
      const select = document.createElement("button");
      select.type = "button";
      select.className = "workspace-select";
      select.dataset.workspaceId = record.workspace_id;
      select.setAttribute("aria-pressed", String(selectedWorkspace?.workspace_id === record.workspace_id));
      const name = document.createElement("strong");
      name.textContent = record.name;
      const details = document.createElement("small");
      details.textContent = "Revision " + record.revision + " · " + record.workspace_id;
      select.append(name, details);
      select.addEventListener("click", () => loadWorkspace(record.workspace_id));
      item.append(select);
      workspaceList.append(item);
    }
  }

  async function loadWorkspaces(token = activeToken, { append = false } = {}) {
    if (!token) {
      setWorkspaceState("unknown", "UNKNOWN · Authentication required", "Enter the local bearer token and check the service before loading workspaces.");
      return;
    }
    if (!append) {
      workspaceOffset = 0;
      workspaceHasMore = false;
      workspaceMoreButton.hidden = true;
      workspaceMoreButton.disabled = true;
    }
    setWorkspaceState("unknown", "PENDING · Loading", "Reading workspace metadata from the local SQLite store.");
    try {
      const requestedOffset = append ? workspaceOffset : 0;
      const { response, payload } = await requestJson(
        "/v1/workspaces?limit=" + workspacePageSize + "&offset=" + requestedOffset, "GET", token
      );
      if (!response.ok) {
        const message = payload?.error?.message || "Workspace list request failed.";
        setWorkspaceState("failed", "FAIL · HTTP " + response.status, message);
        return;
      }
      if (!Array.isArray(payload.workspaces) || payload.count !== payload.workspaces.length ||
          payload.limit !== workspacePageSize || payload.offset !== requestedOffset ||
          typeof payload.has_more !== "boolean" ||
          !payload.workspaces.every((item) => item && typeof item.workspace_id === "string" &&
            typeof item.name === "string" && Number.isInteger(item.revision))) {
        setWorkspaceState("unknown", "UNKNOWN · Invalid response", "The workspace endpoint returned data outside the supported response contract.");
        return;
      }
      renderWorkspaces(payload.workspaces, { append });
      workspaceOffset = requestedOffset + payload.count;
      workspaceHasMore = payload.has_more;
      workspaceMoreButton.hidden = !workspaceHasMore;
      workspaceMoreButton.disabled = false;
      setWorkspaceState("ready", "READY · " + workspaceOffset + " loaded", "Workspace records were read from the configured local SQLite store.");
    } catch (_error) {
      setWorkspaceState("failed", "FAIL · Connection error", "The workspace API could not be reached.");
      setSettingsState("failed", "FAIL · Connection error", "The local settings API could not be reached.");
      setDiagnosticsState("failed", "FAIL · Connection error", "The local diagnostics API could not be reached.");
    }
  }

  async function loadWorkspace(workspaceId, { force = false } = {}) {
    if (!activeToken || loadingWorkspaceId === workspaceId) return;
    if (!force && selectedWorkspace?.workspace_id === workspaceId && !workspaceEditor.hidden) return;
    const loadSequence = ++workspaceLoadSequence;
    loadingWorkspaceId = workspaceId;
    try {
      const { response, payload } = await requestJson("/v1/workspaces/" + encodeURIComponent(workspaceId), "GET", activeToken);
      if (loadSequence !== workspaceLoadSequence) return;
      if (!response.ok) {
        setWorkspaceState("failed", "FAIL · HTTP " + response.status, payload?.error?.message || "Workspace could not be loaded.");
        return;
      }
      const record = payload.workspace;
      if (!record || record.workspace_id !== workspaceId || !Number.isInteger(record.revision) ||
          typeof record.name !== "string" || typeof record.description !== "string" ||
          !record.metadata || typeof record.metadata !== "object" || Array.isArray(record.metadata)) {
        setWorkspaceState("unknown", "UNKNOWN · Invalid response", "The workspace item did not match the supported response contract.");
        return;
      }
      selectedWorkspace = record;
      byId("workspace-edit-name").value = record.name;
      byId("workspace-edit-description").value = record.description;
      byId("workspace-edit-metadata").value = JSON.stringify(record.metadata, null, 2);
      byId("workspace-edit-state").textContent = "Selected revision " + record.revision + ". Updates use optimistic revision checks.";
      workspaceEditor.hidden = false;
      workspaceReloadButton.hidden = true;
      for (const button of workspaceList.querySelectorAll("[data-workspace-id]")) {
        button.setAttribute("aria-pressed", String(button.dataset.workspaceId === record.workspace_id));
      }
    } catch (_error) {
      if (loadSequence === workspaceLoadSequence) {
        setWorkspaceState("failed", "FAIL · Connection error", "The selected workspace could not be loaded.");
      }
    } finally {
      if (loadSequence === workspaceLoadSequence) loadingWorkspaceId = null;
    }
  }

  navigationToggle.addEventListener("click", () => {
    const open = shell.classList.toggle("nav-open");
    navigationToggle.setAttribute("aria-expanded", String(open));
    navigationToggle.setAttribute("aria-label", open ? "Close navigation" : "Open navigation");
  });

  document.querySelectorAll("#primary-navigation a").forEach((link) => {
    link.addEventListener("click", () => {
      shell.classList.remove("nav-open");
      navigationToggle.setAttribute("aria-expanded", "false");
      navigationToggle.setAttribute("aria-label", "Open navigation");
    });
  });

  themeToggle.addEventListener("click", () => {
    const nextTheme = document.documentElement.dataset.theme === "light" ? "dark" : "light";
    applyTheme(nextTheme);
    if (settingsLoaded) {
      settingsTheme.value = nextTheme;
      updateSettingsDirtyState();
    }
  });

  settingsTheme.addEventListener("change", () => {
    applyTheme(settingsTheme.value);
    updateSettingsDirtyState();
  });
  settingsPageSize.addEventListener("change", updateSettingsDirtyState);
  settingsSaveButton.addEventListener("click", () => saveSettings());
  settingsReloadButton.addEventListener("click", async () => {
    if (!activeToken) return;
    settingsReloadButton.disabled = true;
    await loadSettings(activeToken);
    await loadWorkspaces(activeToken);
    settingsReloadButton.disabled = false;
  });

  diagnosticsRefreshButton.addEventListener("click", () => loadDiagnostics());

  checkButton.addEventListener("click", async () => {
    const token = tokenInput.value;
    if (!token) {
      activeToken = null;
      clearSettingsState();
      clearDiagnosticsState();
      clearAppsState();
      setServiceState("unknown", "UNKNOWN · Token required", "Enter the local bearer token to check the CAD Generator API.");
      tokenInput.focus();
      return;
    }
    activeToken = token;
    clearSettingsState();
    clearDiagnosticsState();
    checkButton.disabled = true;
    setServiceState("unknown", "PENDING · Checking", "Requesting the existing authenticated /health endpoint.");
    try {
      const { response, payload } = await requestJson("/health", "GET", token);
      if (!response.ok) {
        const message = payload?.error?.message || "The service rejected the health request.";
        setServiceState("failed", "FAIL · HTTP " + response.status, message);
        setWorkspaceState("failed", "FAIL · Authentication", "The service rejected the supplied token.");
        setCatalogueState("failed", "FAIL · Authentication", "The service rejected the supplied token.");
        setSettingsState("failed", "FAIL · Authentication", "The service rejected the supplied token.");
        setDiagnosticsState("failed", "FAIL · Authentication", "The service rejected the supplied token.");
        setAppsState("failed", "FAIL · Authentication", "The service rejected the supplied token.");
        return;
      }
      if (payload.status === "READY" && payload.service === "cad-generator" && payload.api_version === "1.0") {
        setServiceState("ready", "PASS · CAD API READY", "Verified CAD Generator API v" + payload.api_version + ". This does not establish platform-wide health.");
        await Promise.all([
          checkPlatformStatus(token),
          loadCatalogue(token),
          loadApps(token),
          loadSettings(token),
          loadDiagnostics(token)
        ]);
        await loadWorkspaces(token);
      } else {
        setServiceState("unknown", "UNKNOWN · Unexpected response", "The endpoint responded, but its payload did not match the known CAD health contract.");
      }
    } catch (_error) {
      setServiceState("failed", "FAIL · Connection error", "The local CAD Generator API could not be reached. Confirm that its loopback service is running.");
      setWorkspaceState("failed", "FAIL · Connection error", "The workspace API could not be reached.");
      setDiagnosticsState("failed", "FAIL · Connection error", "The local diagnostics API could not be reached.");
    } finally {
      checkButton.disabled = false;
    }
  });

  clearButton.addEventListener("click", () => {
    tokenInput.value = "";
    activeToken = null;
    selectedWorkspace = null;
    workspaceLoadSequence += 1;
    loadingWorkspaceId = null;
    workspaceEditor.hidden = true;
    workspaceList.replaceChildren();
    workspaceReloadButton.hidden = true;
    workspaceMoreButton.hidden = true;
    workspaceOffset = 0;
    workspaceHasMore = false;
    setServiceState("unknown", "UNKNOWN · Not checked", "Local token cleared from this page's memory.");
    setPlatformState("unknown", "UNKNOWN · Not checked", "Platform status was cleared; run Check service to verify it again.");
    setWorkspaceState("unknown", "UNKNOWN · Not loaded", "The token was cleared; workspace data is no longer accessible.");
    setCatalogueState("unknown", "UNKNOWN · Not loaded", "The token was cleared; catalogue data is no longer accessible.");
    clearAppsState();
    clearSettingsState();
    clearDiagnosticsState();
    moduleList.replaceChildren();
    functionList.replaceChildren();
    toolList.replaceChildren();
    tokenInput.focus();
  });

  workspaceMoreButton.addEventListener("click", async () => {
    if (!workspaceHasMore || workspaceMoreButton.disabled) return;
    workspaceMoreButton.disabled = true;
    try {
      await loadWorkspaces(activeToken, { append: true });
    } finally {
      workspaceMoreButton.disabled = false;
    }
  });

  workspaceReloadButton.addEventListener("click", async () => {
    if (!selectedWorkspace || !activeToken) return;
    workspaceReloadButton.disabled = true;
    try {
      await loadWorkspace(selectedWorkspace.workspace_id, { force: true });
    } finally {
      workspaceReloadButton.disabled = false;
    }
  });

  workspaceCreateButton.addEventListener("click", async () => {
    if (!activeToken) {
      setWorkspaceState("unknown", "UNKNOWN · Authentication required", "Check the service before creating a workspace.");
      return;
    }
    if (creatingWorkspace) return;
    creatingWorkspace = true;
    workspaceCreateButton.disabled = true;
    try {
      const body = {
        name: byId("workspace-name").value,
        description: byId("workspace-description").value,
        metadata: parseMetadata("workspace-metadata")
      };
      const { response, payload } = await requestJson("/v1/workspaces", "POST", activeToken, body);
      if (!response.ok) {
        setWorkspaceState("failed", "FAIL · HTTP " + response.status, payload?.error?.message || "Workspace creation failed.");
        return;
      }
      byId("workspace-name").value = "";
      byId("workspace-description").value = "";
      byId("workspace-metadata").value = "{}";
      setWorkspaceState("ready", "READY · Created", "Workspace " + payload.workspace.name + " was saved locally.");
      await loadWorkspaces();
      await loadWorkspace(payload.workspace.workspace_id);
    } catch (error) {
      setWorkspaceState("failed", "FAIL · Invalid input", error.message);
    } finally {
      creatingWorkspace = false;
      workspaceCreateButton.disabled = false;
    }
  });

  workspaceSaveButton.addEventListener("click", async () => {
    if (!activeToken || !selectedWorkspace || savingWorkspace) return;
    savingWorkspace = true;
    workspaceSaveButton.disabled = true;
    try {
      const body = {
        expected_revision: selectedWorkspace.revision,
        name: byId("workspace-edit-name").value,
        description: byId("workspace-edit-description").value,
        metadata: parseMetadata("workspace-edit-metadata")
      };
      const { response, payload } = await requestJson(
        "/v1/workspaces/" + encodeURIComponent(selectedWorkspace.workspace_id),
        "PUT", activeToken, body
      );
      if (response.status === 409) {
        setWorkspaceState("failed", "FAIL · Revision conflict", "Your draft is preserved. Another client saved a newer revision; use Reload latest to replace this draft explicitly.");
        workspaceReloadButton.hidden = false;
        return;
      }
      if (!response.ok) {
        setWorkspaceState("failed", "FAIL · HTTP " + response.status, payload?.error?.message || "Workspace update failed.");
        return;
      }
      if (!payload.workspace || payload.workspace.workspace_id !== selectedWorkspace.workspace_id ||
          payload.workspace.name !== body.name.trim() || payload.workspace.revision !== body.expected_revision + 1) {
        setWorkspaceState("unknown", "UNKNOWN · Invalid update response", "The server response did not confirm the requested workspace revision.");
        return;
      }
      const workspaceId = selectedWorkspace.workspace_id;
      const { response: verifyResponse, payload: verifyPayload } = await requestJson(
        "/v1/workspaces/" + encodeURIComponent(workspaceId), "GET", activeToken
      );
      const persistedWorkspace = verifyPayload?.workspace;
      if (!verifyResponse.ok || !persistedWorkspace ||
          persistedWorkspace.workspace_id !== workspaceId ||
          persistedWorkspace.name !== payload.workspace.name ||
          persistedWorkspace.description !== payload.workspace.description ||
          persistedWorkspace.revision !== payload.workspace.revision) {
        setWorkspaceState("unknown", "UNKNOWN · Persistence verification failed", "The update response was received, but a follow-up read did not confirm the saved workspace. The editor draft has been retained.");
        return;
      }
      selectedWorkspace = persistedWorkspace;
      byId("workspace-edit-state").textContent = "Saved revision " + selectedWorkspace.revision + ". Verified by a follow-up read.";
      workspaceReloadButton.hidden = true;
      setWorkspaceState("ready", "READY · Saved", "The updated workspace was read back from local SQLite storage.");
      const selectedButton = workspaceList.querySelector(
        '[data-workspace-id="' + CSS.escape(workspaceId) + '"]'
      );
      if (selectedButton) {
        const name = selectedButton.querySelector("strong");
        const details = selectedButton.querySelector("small");
        if (name) name.textContent = selectedWorkspace.name;
        if (details) details.textContent = "Revision " + selectedWorkspace.revision + " · " + workspaceId;
      }
    } catch (error) {
      setWorkspaceState("failed", "FAIL · Invalid input", error.message);
    } finally {
      savingWorkspace = false;
      workspaceSaveButton.disabled = false;
    }
  });

  tokenInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") checkButton.click();
  });
})();
