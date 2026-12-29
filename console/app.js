const $ = id => document.getElementById(id);
const encoder = new TextEncoder();
const hex = data => Array.from(new Uint8Array(data), b => b.toString(16).padStart(2, "0")).join("");
const encode = s => encodeURIComponent(s).replace(/[!'()*]/g, c => "%" + c.charCodeAt(0).toString(16).toUpperCase());
const sha = async s => hex(await crypto.subtle.digest("SHA-256", encoder.encode(s)));
const field = (element, name) => element.querySelector(name)?.textContent ?? "";
const message = (text, error = false) => {
  const output = document.querySelector("output");
  output.textContent = text;
  output.className = error ? "error" : "";
};
let access, secret, bucket = "", items = [], next = "", generation = 0;
$("host").textContent = location.host;

async function hmac(key, value) {
  const k = await crypto.subtle.importKey("raw", key, {name: "HMAC", hash: "SHA-256"}, false, ["sign"]);
  return crypto.subtle.sign("HMAC", k, encoder.encode(value));
}

// Use the public S3 API. Credentials live only in this page's memory.
async function request(method, path, params = {}, body) {
  if (!crypto.subtle) throw Error("Use HTTPS or localhost for browser signing.");
  if (path.split("/").some(segment => segment === "." || segment === "..")) {
    throw Error("Use an S3 client for keys with dot segments.");
  }
  const date = new Date().toISOString().replace(/[:-]|\.\d+/g, "");
  const day = date.slice(0, 8);
  const scope = `${day}/us-east-1/s3/aws4_request`;
  const query = Object.keys(params).sort().map(name => `${encode(name)}=${encode(params[name])}`).join("&");
  const uri = path.split("/").map(encode).join("/");
  const names = "host;x-amz-content-sha256;x-amz-date";
  const headers = `host:${location.host}\nx-amz-content-sha256:UNSIGNED-PAYLOAD\nx-amz-date:${date}\n`;
  const canonical = [method, uri, query, headers, names, "UNSIGNED-PAYLOAD"].join("\n");
  let key = encoder.encode("AWS4" + secret);
  for (const part of scope.split("/")) key = await hmac(key, part);
  const sig = hex(await hmac(key, `AWS4-HMAC-SHA256\n${date}\n${scope}\n${await sha(canonical)}`));
  const response = await fetch(uri + (query ? "?" + query : ""), {
    method, body, redirect: "error", cache: "no-store", headers: {
      "x-amz-date": date, "x-amz-content-sha256": "UNSIGNED-PAYLOAD",
      Authorization: `AWS4-HMAC-SHA256 Credential=${access}/${scope}, SignedHeaders=${names}, Signature=${sig}`,
    },
  });
  if (!response.ok) {
    const doc = new DOMParser().parseFromString(await response.text(), "application/xml");
    throw Error(field(doc, "Code") || response.statusText);
  }
  return response;
}

function run(action) {
  return async event => {
    event.preventDefault();
    message("");
    try { await action(event); } catch (err) { message(err.message, true); }
  };
}

function button(label, action, style = "link") {
  const el = document.createElement("button");
  el.textContent = label;
  el.className = style;
  el.onclick = run(action);
  return el;
}

async function download(item) {
  const response = await request("GET", item.path);
  const a = document.createElement("a");
  a.download = item.name.split("/").pop() || "download";
  a.href = URL.createObjectURL(await response.blob());
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 60000);
}

function draw() {
  const tbody = document.querySelector("tbody");
  tbody.replaceChildren();
  for (const item of items) {
    if (!item.name.toLowerCase().includes($("filter").value.toLowerCase())) continue;
    const row = tbody.insertRow();
    const name = row.insertCell();
    if (bucket) name.textContent = item.name;
    else name.append(button(item.name, () => load(item.name)));
    row.insertCell().textContent = new Date(item.date).toLocaleString();
    const size = row.insertCell();
    size.hidden = !bucket;
    if (bucket) size.textContent = Number(item.size).toLocaleString() + " B";
    const actions = row.insertCell();
    if (bucket) actions.append(button("Download", () => download(item)));
    actions.append(button("Delete", async () => {
      if (!confirm(`Delete ${item.name}? This cannot be undone.`)) return;
      await request("DELETE", item.path);
      await load(bucket);
    }, "delete"));
  }
  $("count").textContent = `${tbody.rows.length} of ${items.length}`;
  $("empty").hidden = tbody.rows.length !== 0;
  $("more").hidden = !next;
}

async function load(name, token = "") {
  const id = ++generation;
  const params = name ? {"list-type": "2", "max-keys": "100"} : {};
  if (token) params["continuation-token"] = token;
  const response = await request("GET", "/" + name, params);
  const doc = new DOMParser().parseFromString(await response.text(), "application/xml");
  if (id !== generation) return;
  if (!token) { items = []; $("filter").value = ""; }
  bucket = name;
  next = field(doc, "NextContinuationToken");
  for (const entry of doc.querySelectorAll(bucket ? "Contents" : "Bucket")) {
    const key = field(entry, bucket ? "Key" : "Name");
    items.push({name: key, path: bucket ? `/${bucket}/${key}` : "/" + key,
      size: field(entry, "Size"), date: field(entry, bucket ? "LastModified" : "CreationDate")});
  }
  $("login").hidden = true;
  $("workspace").hidden = $("logout").hidden = false;
  $("title").textContent = bucket || "Buckets";
  $("crumb").textContent = bucket ? "/ Objects" : "/ All buckets";
  $("date").textContent = bucket ? "Modified" : "Created";
  $("create").hidden = !!bucket;
  $("upload").hidden = $("size").hidden = !bucket;
  draw();
  const metrics = await (await request("GET", "/.kooler/metrics")).text();
  if (id !== generation) return;
  $("metrics").replaceChildren();
  for (const [key, label] of [["connections","Connections"],["sent_object_bytes","Bytes served"],["http_5xx","Server errors"]]) {
    const span = document.createElement("span");
    span.textContent = `${label}: ${metrics.match(new RegExp(`kooler_${key}_total (\\d+)`))?.[1] ?? "—"}`;
    $("metrics").append(span);
  }
}

$("login").onsubmit = run(async () => {
  access = $("access").value.trim();
  secret = $("secret").value;
  $("secret").value = "";
  await load("");
});
$("logout").onclick = () => location.reload();
$("filter").oninput = draw;
$("refresh").onclick = run(() => load(bucket));
$("home").onclick = run(() => load(""));
$("more").onclick = run(() => load(bucket, next));
const dialog = document.querySelector("dialog");
$("create").onclick = () => dialog.showModal();
$("cancel").onclick = () => dialog.close();
$("new").onsubmit = run(async () => {
  dialog.close();
  await request("PUT", "/" + $("bucket").value);
  $("bucket").value = "";
  await load("");
});
$("upload").onclick = () => $("file").click();
$("file").onchange = run(async () => {
  const file = $("file").files[0];
  if (!file) return;
  $("file").value = "";
  const target = bucket;
  if (items.some(item => item.name === file.name) && !confirm(`Replace ${file.name}?`)) return;
  message(`Uploading ${file.name}…`);
  await request("PUT", `/${target}/${file.name}`, {}, file);
  message("Upload complete.");
  if (target === bucket) await load(bucket);
});
