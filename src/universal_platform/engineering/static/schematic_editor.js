(() => {
  "use strict";
  const byId = (id) => document.getElementById(id);
  const token = byId("token");
  const documentId = byId("document-id");
  const source = byId("source");
  const status = byId("status");
  const revision = byId("revision");
  const saveButton = byId("save");
  const ercButton = byId("erc");
  const findings = byId("findings");
  const summary = byId("erc-summary");
  let currentRevision = null;
  let loadedId = null;
  source.value = JSON.stringify({schema_version:"1.0",components:[],nets:[]}, null, 2);

  function setStatus(message, kind) {
    status.textContent = message;
    status.className = kind || "";
  }
  function validId(value) {
    return /^[a-z0-9]+(?:[._-][a-z0-9]+)*$/.test(value);
  }
  async function request(path, method, body) {
    const headers = {Authorization:"Bearer " + token.value.trim()};
    const options = {method, headers};
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    const response = await fetch(path, options);
    const payload = await response.json();
    if (!response.ok) {
      const error = payload.error || {};
      throw new Error((error.code || response.status) + ": " + (error.message || "Request failed"));
    }
    return payload;
  }
  function setDocument(payload) {
    source.value = JSON.stringify(payload.schematic, null, 2);
    currentRevision = payload.revision;
    loadedId = payload.schematic_id;
    revision.textContent = "Loaded " + loadedId + " · revision " + currentRevision + " · SHA-256 " + payload.content_sha256;
    saveButton.disabled = false;
    ercButton.disabled = false;
    findings.replaceChildren();
    summary.textContent = "Document loaded. Run ERC to inspect modeled electrical rules.";
  }
  byId("load").addEventListener("click", async () => {
    const id = documentId.value.trim();
    if (!token.value.trim() || !validId(id)) return setStatus("Enter a token and a valid document ID.", "error");
    setStatus("Loading schematic…");
    try {
      const payload = await request("/v1/schematics/" + encodeURIComponent(id), "GET");
      setDocument(payload);
      setStatus("Schematic loaded from local SQLite storage.", "success");
    } catch (error) {
      if (String(error.message).startsWith("SCHEMATIC_NOT_FOUND")) {
        currentRevision = null;
        loadedId = id;
        revision.textContent = "New document · first save will create revision 1";
        saveButton.disabled = false;
        ercButton.disabled = true;
        setStatus("No saved document with this ID. Create a new schematic in the editor and save it.", "success");
      } else setStatus(error.message, "error");
    }
  });
  byId("format").addEventListener("click", () => {
    try { source.value = JSON.stringify(JSON.parse(source.value), null, 2); setStatus("JSON formatted."); }
    catch (error) { setStatus("Invalid JSON: " + error.message, "error"); }
  });
  saveButton.addEventListener("click", async () => {
    const id = documentId.value.trim();
    if (!token.value.trim() || !validId(id)) return setStatus("Enter a token and a valid document ID.", "error");
    try {
      const model = JSON.parse(source.value);
      setStatus("Validating and saving revision…");
      const payload = await request("/v1/schematics/" + encodeURIComponent(id), "PUT", {
        schematic:model, expected_revision: loadedId === id ? currentRevision : null
      });
      setDocument(payload);
      setStatus("Saved revision " + payload.revision + ".", "success");
    } catch (error) { setStatus(error.message, "error"); }
  });
  ercButton.addEventListener("click", async () => {
    const id = documentId.value.trim();
    if (loadedId !== id || currentRevision === null) return setStatus("Save or load this document before running ERC.", "error");
    try {
      setStatus("Running static ERC v1.0…");
      const payload = await request("/v1/schematics/" + encodeURIComponent(id) + "/erc", "POST", {});
      const result = payload.result;
      const counts = result.summary;
      summary.textContent = result.status + " · " + counts.finding_count + " findings · " +
        counts.error_count + " errors · " + counts.warning_count + " warnings";
      summary.className = result.status === "PASS" ? "success" : "error";
      findings.replaceChildren();
      for (const item of result.findings) {
        const li = document.createElement("li");
        const title = document.createElement("div");
        title.className = "finding-title";
        title.textContent = item.severity + " · " + item.rule_id + " · " + item.message;
        const detail = document.createElement("div");
        detail.className = "finding-meta";
        detail.textContent = item.object_refs.join(", ") + " — " + item.recommendation;
        li.append(title, detail);
        findings.append(li);
      }
      setStatus("ERC completed for saved revision " + currentRevision + ".", "success");
    } catch (error) { setStatus(error.message, "error"); }
  });
  token.addEventListener("input", () => {
    const enabled = token.value.trim().length >= 32;
    byId("load").disabled = !enabled;
    if (!enabled) setStatus("Enter the local API token to connect.");
  });
  byId("load").disabled = true;
})();
