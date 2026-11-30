(() => {
  "use strict";
  const byId = (id) => document.getElementById(id);
  const token = byId("token"), documentId = byId("document-id"), source = byId("source");
  const status = byId("status"), revision = byId("revision"), saveButton = byId("save");
  const ercButton = byId("erc"), findings = byId("findings"), summary = byId("erc-summary");
  const canvas = byId("schematic-canvas"), canvasHelp = byId("canvas-help");
  const NS = "http://www.w3.org/2000/svg";
  let currentRevision = null, loadedId = null, selectedPin = null, layoutRevision = null;
  const positions = new Map();
  source.value = JSON.stringify({schema_version:"1.0",components:[],nets:[]}, null, 2);

  function setStatus(message, kind) { status.textContent = message; status.className = kind || ""; }
  function validId(value) { return /^[a-z0-9]+(?:[._-][a-z0-9]+)*$/.test(value); }
  function modelFromEditor() {
    const model = JSON.parse(source.value);
    if (!model || model.schema_version !== "1.0" || !Array.isArray(model.components) || !Array.isArray(model.nets))
      throw new Error("Expected a SchematicModel v1.0 with components and nets arrays.");
    return model;
  }
  function writeModel(model) { source.value = JSON.stringify(model, null, 2); drawCanvas(model); }
  async function request(path, method, body) {
    const headers = {Authorization:"Bearer " + token.value.trim()}, options = {method, headers};
    if (body !== undefined) { headers["Content-Type"] = "application/json"; options.body = JSON.stringify(body); }
    const response = await fetch(path, options), payload = await response.json();
    if (!response.ok) {
      const error = payload.error || {};
      throw new Error((error.code || response.status) + ": " + (error.message || "Request failed"));
    }
    return payload;
  }
  function setDocument(payload, preservePositions = false) {
    source.value = JSON.stringify(payload.schematic, null, 2);
    currentRevision = payload.revision; loadedId = payload.schematic_id;
    if (!preservePositions) { positions.clear(); layoutRevision = null; }
    selectedPin = null;
    byId("save-layout").disabled = false;
    revision.textContent = "Loaded " + loadedId + " · revision " + currentRevision + " · SHA-256 " + payload.content_sha256;
    saveButton.disabled = false; ercButton.disabled = false;
    findings.replaceChildren(); summary.textContent = "Document loaded. Run ERC to inspect modeled electrical rules.";
    drawCanvas(payload.schematic);
  }
  function buildLayout(model) {
    const symbols = new Map(), placements = [], netRoutes = [];
    model.components.forEach((component, index) => {
      const position = positions.get(component.component_id) || {x:110+(index%3)*300,y:110+Math.floor(index/3)*150};
      const count = component.pins.length, rows = Math.max(1, Math.ceil(count / 2));
      const height = Math.max(12, rows * 4 + 4);
      if (!symbols.has(component.symbol_id)) {
        const pins = component.pins.map((pin, pinIndex) => {
          const left = count === 1 || pinIndex % 2 === 0;
          const sideIndex = left ? Math.floor(pinIndex / 2) : Math.floor((pinIndex - 1) / 2);
          const sideCount = left ? Math.ceil(count / 2) : Math.floor(count / 2);
          return {number:pin.number,local_position:{x_mm:left?-11.6:11.6,y_mm:(sideIndex-(sideCount-1)/2)*4}};
        });
        symbols.set(component.symbol_id, {
          symbol_id:component.symbol_id,width_mm:28,height_mm:height,pins,
          graphics:[{graphic_id:"body",kind:"RECTANGLE",points:[
            {x_mm:-6,y_mm:-height/2+1},{x_mm:6,y_mm:height/2-1}
          ]}]
        });
      }
      placements.push({component_id:component.component_id,x_mm:position.x/5,y_mm:position.y/5,rotation_rad:0});
    });
    model.nets.forEach((net) => {
      const terminals = net.terminals || [];
      if (terminals.length < 2) return;
      for (let index=1; index<terminals.length; index++) {
        netRoutes.push({
          route_id:"route."+net.net_id.replace(/[^a-z0-9._/-]/g,"-")+"."+index,
          net_id:net.net_id,start_pin:terminals[0],end_pin:terminals[index],waypoints:[]
        });
      }
    });
    return {schema_version:"1.0",layout_id:"layout."+loadedId,page_width_mm:200,page_height_mm:120,
      symbols:[...symbols.values()],component_placements:placements,net_routes:netRoutes};
  }
  async function loadLayout() {
    if (!loadedId || currentRevision === null) throw new Error("Save or load the schematic before loading its layout.");
    const payload = await request("/v1/schematics/"+encodeURIComponent(loadedId)+"/layout","GET");
    positions.clear();
    payload.layout.component_placements.forEach(item=>positions.set(item.component_id,{x:item.x_mm*5,y:item.y_mm*5}));
    layoutRevision = payload.revision;
    drawCanvas(modelFromEditor());
    canvasHelp.textContent = "Loaded persistent layout revision "+layoutRevision+".";
    return payload;
  }
  function svg(tag, attrs, parent) {
    const node = document.createElementNS(NS, tag);
    for (const [key, value] of Object.entries(attrs || {})) node.setAttribute(key, String(value));
    if (parent) parent.append(node);
    return node;
  }
  function label(parent, x, y, text, className) {
    const node = svg("text", {x, y, class:className}, parent); node.textContent = text; return node;
  }
  function pinKey(ref) { return ref.component_id + "::" + ref.pin_id; }
  function pinLocations(model) {
    const locations = new Map();
    for (const component of model.components) {
      const p = positions.get(component.component_id);
      const count = component.pins.length;
      component.pins.forEach((pin, index) => {
        const side = count === 1 || index % 2 === 0 ? -1 : 1;
        const sideIndex = side < 0 ? Math.floor(index / 2) : Math.floor((index - 1) / 2);
        const sideCount = side < 0 ? Math.ceil(count / 2) : Math.floor(count / 2);
        const y = p.y + (sideIndex - (sideCount - 1) / 2) * 20;
        locations.set(pinKey({component_id:component.component_id,pin_id:pin.pin_id}), {x:p.x + side * 58,y});
      });
    }
    return locations;
  }
  function drawCanvas(model) {
    try {
      if (!model || !Array.isArray(model.components) || !Array.isArray(model.nets)) throw new Error("Invalid schematic collections.");
      canvas.replaceChildren();
      for (let x=20;x<1000;x+=20) for (let y=20;y<600;y+=20)
        svg("circle",{cx:x,cy:y,r:0.8,fill:"#293747"},canvas);
      const stepX = Math.max(180, Math.min(300, 820 / Math.max(1, Math.ceil(Math.sqrt(model.components.length)))));
      model.components.forEach((component,index) => {
        if (!positions.has(component.component_id)) positions.set(component.component_id,{x:110+(index%3)*300,y:110+Math.floor(index/3)*150});
      });
      const pins = pinLocations(model);
      for (const net of model.nets) {
        const terminals = (net.terminals || []).map(ref => pins.get(pinKey(ref))).filter(Boolean);
        if (terminals.length >= 2) {
          const anchor = terminals[0];
          for (const point of terminals.slice(1)) {
            const middle = (anchor.x + point.x) / 2;
            svg("polyline",{points:anchor.x+","+anchor.y+" "+middle+","+anchor.y+" "+middle+","+point.y+" "+point.x+","+point.y,class:"wire"},canvas);
          }
          label(canvas,anchor.x+8,anchor.y-9,net.name || net.net_id,"pin-label");
        }
      }
      for (const component of model.components) {
        const p = positions.get(component.component_id), group = svg("g",{class:"component","data-component":component.component_id},canvas);
        svg("rect",{x:p.x-48,y:p.y-27,width:96,height:54,rx:7,class:"component-body"},group);
        label(group,p.x,p.y-3,component.reference_designator,"component-label");
        label(group,p.x,p.y+16,component.value || component.symbol_id,"component-value");
        component.pins.forEach((pin,index) => {
          const point = pins.get(pinKey({component_id:component.component_id,pin_id:pin.pin_id}));
          const circle = svg("circle",{cx:point.x,cy:point.y,r:6,class:"pin"+(selectedPin && pinKey(selectedPin)===pinKey({component_id:component.component_id,pin_id:pin.pin_id})?" selected":"")},canvas);
          circle.addEventListener("click",(event) => { event.stopPropagation(); selectPin({component_id:component.component_id,pin_id:pin.pin_id},pin.name); });
          label(canvas,point.x+(point.x<p.x?-12:12),point.y-9,pin.number,"pin-label").setAttribute("text-anchor",point.x<p.x?"end":"start");
        });
        group.addEventListener("pointerdown",(event) => {
          if (event.target !== group && event.target.tagName.toLowerCase() !== "rect") return;
          event.preventDefault();
          const start = {x:event.clientX,y:event.clientY,origin:{...p}};
          group.setPointerCapture?.(event.pointerId);
          const move = (next) => {
            const bounds = canvas.getBoundingClientRect(), sx=1000/bounds.width, sy=600/bounds.height;
            positions.set(component.component_id,{x:Math.max(65,Math.min(935,start.origin.x+(next.clientX-start.x)*sx)),y:Math.max(40,Math.min(560,start.origin.y+(next.clientY-start.y)*sy))});
            drawCanvas(model);
          };
          const up = () => { canvas.removeEventListener("pointermove",move); canvas.removeEventListener("pointerup",up); canvas.removeEventListener("pointercancel",up); };
          canvas.addEventListener("pointermove",move); canvas.addEventListener("pointerup",up,{once:true}); canvas.addEventListener("pointercancel",up,{once:true});
        });
      }
      canvasHelp.textContent = model.components.length + " components · " + model.nets.length + " nets · drag symbols to arrange · click two pins to connect";
    } catch (error) {
      canvas.replaceChildren(); canvasHelp.textContent = "Canvas could not render: " + error.message;
    }
  }
  function selectPin(ref, name) {
    if (!selectedPin) {
      selectedPin = ref; canvasHelp.textContent = "Selected " + name + ". Now click a second pin to create a net."; drawCanvas(modelFromEditor()); return;
    }
    const first = selectedPin; selectedPin = null;
    if (pinKey(first) === pinKey(ref)) { drawCanvas(modelFromEditor()); return; }
    try {
      const model = modelFromEditor();
      const firstNet = model.nets.find(net => net.terminals.some(item=>pinKey(item)===pinKey(first)));
      const secondNet = model.nets.find(net => net.terminals.some(item=>pinKey(item)===pinKey(ref)));
      if (firstNet && firstNet === secondNet) { canvasHelp.textContent = "These pins are already on the same net."; drawCanvas(model); return; }
      if (firstNet && secondNet) {
        firstNet.terminals = [...firstNet.terminals,...secondNet.terminals.filter(item=>!firstNet.terminals.some(existing=>pinKey(existing)===pinKey(item)))];
        model.nets = model.nets.filter(net=>net!==secondNet);
      } else if (firstNet) firstNet.terminals.push(ref);
      else if (secondNet) secondNet.terminals.push(first);
      else {
        const used = new Set(model.nets.map(net=>net.net_id));
        let index = 1; while (used.has("net."+index)) index++;
        model.nets.push({net_id:"net."+index,name:"NET"+index,terminals:[first,ref]});
      }
      writeModel(model); setStatus("Netlist updated in the editor. Save revision to persist it.", "success");
      canvasHelp.textContent = "Connection added. Save the document to persist the updated netlist.";
    } catch (error) { setStatus(error.message,"error"); }
  }
  byId("load").addEventListener("click", async () => {
    const id=documentId.value.trim();
    if (!token.value.trim() || !validId(id)) return setStatus("Enter a token and a valid document ID.","error");
    setStatus("Loading schematic…");
    try { setDocument(await request("/v1/schematics/"+encodeURIComponent(id),"GET")); try { await loadLayout(); setStatus("Schematic and persistent layout loaded.","success"); } catch(layoutError) { if (!String(layoutError.message).startsWith("SCHEMATIC_LAYOUT_NOT_FOUND")) throw layoutError; setStatus("Schematic loaded. Arrange symbols and save a new layout.","success"); } }
    catch(error) {
      if (String(error.message).startsWith("SCHEMATIC_NOT_FOUND")) {
        currentRevision=null; loadedId=id; positions.clear();
        revision.textContent="New document · first save will create revision 1";
        saveButton.disabled=false; ercButton.disabled=true; byId("save-layout").disabled=true; layoutRevision=null;
        source.value=JSON.stringify({schema_version:"1.0",components:[],nets:[]},null,2); drawCanvas(modelFromEditor());
        setStatus("No saved document with this ID. Add components and save the new schematic.","success");
      } else setStatus(error.message,"error");
    }
  });
  byId("add-resistor").addEventListener("click",()=>{
    try {
      const model=modelFromEditor(), used=new Set(model.components.map(item=>item.reference_designator));
      let n=1; while(used.has("R"+n)) n++;
      const id="component.r"+n;
      model.components.push({component_id:id,reference_designator:"R"+n,symbol_id:"symbol.resistor.2",
        pins:[{pin_id:"r"+n+".1",number:"1",name:"1",electrical_type:"PASSIVE"},{pin_id:"r"+n+".2",number:"2",name:"2",electrical_type:"PASSIVE"}],
        value:"10k",manufacturer_part:null});
      positions.set(id,{x:150+(model.components.length%3)*260,y:130+Math.floor(model.components.length/3)*130});
      writeModel(model); setStatus("Added R"+n+". Save revision to persist the component.","success");
    } catch(error) { setStatus(error.message,"error"); }
  });
  byId("redraw").addEventListener("click",()=>{try{drawCanvas(modelFromEditor());setStatus("Canvas rendered from the current JSON.","success");}catch(error){setStatus(error.message,"error");}});
  byId("format").addEventListener("click",()=>{try{const model=modelFromEditor();source.value=JSON.stringify(model,null,2);drawCanvas(model);setStatus("JSON formatted and canvas refreshed.","success");}catch(error){setStatus("Invalid schematic JSON: "+error.message,"error");}});
  saveButton.addEventListener("click",async()=>{
    const id=documentId.value.trim();
    if(!token.value.trim()||!validId(id))return setStatus("Enter a token and a valid document ID.","error");
    try{
      const model=modelFromEditor(); setStatus("Validating and saving revision…");
      const payload=await request("/v1/schematics/"+encodeURIComponent(id),"PUT",{schematic:model,expected_revision:loadedId===id?currentRevision:null});
      setDocument(payload,true); setStatus("Saved revision "+payload.revision+". Layout positions remain available; save layout separately.","success");
    }catch(error){setStatus(error.message,"error");}
  });
  byId("save-layout").addEventListener("click",async()=>{
    if(!loadedId||currentRevision===null)return setStatus("Save the schematic document before saving its layout.","error");
    try{
      const model=modelFromEditor(), layout=buildLayout(model);
      const payload=await request("/v1/schematics/"+encodeURIComponent(loadedId)+"/layout","PUT",{
        layout,expected_revision:layoutRevision
      });
      layoutRevision=payload.revision;
      setStatus("Saved persistent layout revision "+layoutRevision+".","success");
      canvasHelp.textContent="Layout revision "+layoutRevision+" stored in SQLite.";
    }catch(error){setStatus(error.message,"error");}
  });
  byId("load-layout").addEventListener("click",async()=>{
    try{await loadLayout();setStatus("Persistent layout loaded.","success");}
    catch(error){setStatus(error.message,"error");}
  });
  ercButton.addEventListener("click",async()=>{
    const id=documentId.value.trim();
    if(loadedId!==id||currentRevision===null)return setStatus("Save or load this document before running ERC.","error");
    try{
      setStatus("Running static ERC v1.0…");
      const payload=await request("/v1/schematics/"+encodeURIComponent(id)+"/erc","POST",{});
      const result=payload.result,counts=result.summary;
      summary.textContent=result.status+" · "+counts.finding_count+" findings · "+counts.error_count+" errors · "+counts.warning_count+" warnings";
      summary.className=result.status==="PASS"?"success":"error"; findings.replaceChildren();
      for(const item of result.findings){
        const li=document.createElement("li"),title=document.createElement("div"),detail=document.createElement("div");
        title.className="finding-title"; title.textContent=item.severity+" · "+item.rule_id+" · "+item.message;
        detail.className="finding-meta"; detail.textContent=item.object_refs.join(", ")+" — "+item.recommendation;
        li.append(title,detail); findings.append(li);
      }
      setStatus("ERC completed for saved revision "+currentRevision+".","success");
    }catch(error){setStatus(error.message,"error");}
  });
  token.addEventListener("input",()=>{
    const enabled=token.value.trim().length>=32; byId("load").disabled=!enabled;
    if(!enabled)setStatus("Enter the local API token to connect.");
  });
  byId("load").disabled=true; byId("save-layout").disabled=true; drawCanvas({components:[],nets:[]});
})();
