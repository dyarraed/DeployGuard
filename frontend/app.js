import { createOrder, getHealth, getOrder, listOrders, updateOrderStatus } from "./api.js";

const byId = (id) => document.getElementById(id);
const money = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
const dateTime = new Intl.DateTimeFormat(undefined, {
  dateStyle: "medium",
  timeStyle: "short",
});

const transitions = {
  pending: ["confirmed", "cancelled"],
  confirmed: ["completed", "cancelled"],
  completed: [],
  cancelled: [],
};

const fetchSize = 100;
const loadLimit = 1000;
const pageSize = 10;
const search = byId("order-search");
const filter = byId("status-filter");
const refresh = byId("refresh-orders");
const form = byId("create-order-form");
const fields = byId("create-order-fields");
const detailFields = byId("order-detail-fields");
const detailState = byId("order-detail-state");
const statusActions = byId("order-status-actions");

let orders = null;
let page = 0;
let loading = false;
let busy = false;
let selected = null;
let detailVersion = 0;
let listFailed = false;

function element(tag, text, className) {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className) node.className = className;
  return node;
}

function reportError(error) {
  const reference = error.requestId ? ` Request ID: ${error.requestId}` : "";
  byId("app-error").textContent = `${error.message}${reference}`;
}

function clearNotices() {
  byId("app-error").textContent = "";
  byId("app-status").textContent = "";
}

function formatMoney(cents) {
  return money.format(cents / 100);
}

function label(status) {
  return status.charAt(0).toUpperCase() + status.slice(1);
}

function updateControls() {
  refresh.disabled = loading || busy;
  search.disabled = orders === null;
  filter.disabled = orders === null;
  fields.disabled = busy;
  for (const button of statusActions.querySelectorAll("button")) {
    button.disabled = busy;
  }
}

function renderOverview() {
  const scope = byId("overview-scope");
  const values = {};

  if (orders !== null) {
    values.total = orders.length;
    const completedOrders = orders.filter((order) => order.status === "completed");
    values.value = formatMoney(completedOrders.reduce((sum, order) => sum + order.total_minor, 0));
    for (const status of Object.keys(transitions)) {
      values[status] = orders.filter((order) => order.status === status).length;
    }
  }

  for (const key of ["total", "value", ...Object.keys(transitions)]) {
    byId(`stat-${key}`).textContent = values[key] ?? "—";
  }

  if (orders === null) {
    scope.textContent = "Statistics appear after orders are loaded.";
  } else {
    const coverage = orders.length === loadLimit
      ? "Based on the first 1,000 orders. More orders may exist."
      : "Based on orders loaded from the API.";
    scope.textContent = listFailed ? `Refresh failed. ${coverage}` : coverage;
  }
}

function renderOrders() {
  const tbody = byId("orders-table-body");
  const state = byId("orders-state");
  const query = search.value.trim().toLowerCase();
  const matches = (orders ?? []).filter((order) =>
    (!filter.value || order.status === filter.value) &&
    (String(order.id).includes(query) || order.product_code.toLowerCase().includes(query)),
  );

  const pages = Math.max(1, Math.ceil(matches.length / pageSize));
  page = Math.min(page, pages - 1);
  tbody.replaceChildren();

  for (const order of matches.slice(page * pageSize, (page + 1) * pageSize)) {
    const row = tbody.insertRow();
    for (const value of [order.id, order.product_code, order.quantity, formatMoney(order.total_minor)]) {
      row.insertCell().textContent = value;
    }

    const badge = element("span", label(order.status), "status-badge");
    badge.dataset.status = order.status;
    row.insertCell().append(badge);
    row.insertCell().textContent = dateTime.format(new Date(order.updated_at));

    const view = element("button", "View", "button button-secondary");
    view.type = "button";
    view.setAttribute("aria-label", `View order ${order.id}`);
    view.disabled = !Number.isSafeInteger(order.id);
    if (view.disabled) view.title = "This order ID exceeds the dashboard's numeric precision.";
    view.addEventListener("click", () => showOrder(order.id));
    row.insertCell().append(view);
  }

  byId("orders-results").setAttribute("aria-busy", String(loading));
  byId("orders-table-wrap").hidden = matches.length === 0;
  byId("orders-pagination").hidden = pages === 1;
  byId("previous-page").disabled = page === 0;
  byId("next-page").disabled = page + 1 === pages;
  byId("page-summary").textContent = `Page ${page + 1} of ${pages}`;

  if (loading) state.textContent = "Loading orders…";
  else if (listFailed) {
    state.textContent = orders === null
      ? "Orders could not be loaded."
      : "Refresh failed. Showing the last loaded results.";
  } else if (orders === null) state.textContent = "Orders have not been loaded yet.";
  else if (matches.length === 0) {
    state.textContent = orders.length ? "No loaded orders match these filters." : "No orders yet.";
  } else state.textContent = `${matches.length} matching orders in the loaded results.`;
}

async function loadOrders() {
  loading = true;
  updateControls();
  renderOrders();

  try {
    const loaded = [];
    for (let offset = 0; offset < loadLimit; offset += fetchSize) {
      const result = await listOrders({ limit: fetchSize, offset });
      if (!Array.isArray(result.items)) throw new Error("The API returned an invalid order list.");
      loaded.push(...result.items);
      if (result.items.length < fetchSize) break;
    }
    orders = loaded;
    listFailed = false;
  } catch (error) {
    listFailed = true;
    reportError(error);
  } finally {
    loading = false;
    renderOverview();
    renderOrders();
    updateControls();
  }
}

function renderDetails(message = "Select an order to view its details.") {
  detailFields.replaceChildren();
  statusActions.replaceChildren();
  detailFields.hidden = selected === null;
  statusActions.hidden = true;
  detailState.textContent = message;
  if (selected === null) return;

  const order = selected;
  const values = [
    ["Order ID", order.id],
    ["Product code", order.product_code],
    ["Quantity", order.quantity],
    ["Unit price", formatMoney(order.unit_price_minor)],
    ["Total", formatMoney(order.total_minor)],
    ["Status", label(order.status)],
    ["Created", dateTime.format(new Date(order.created_at))],
    ["Updated", dateTime.format(new Date(order.updated_at))],
  ];

  detailState.textContent = `Order ${order.id}`;
  for (const [name, value] of values) {
    const pair = element("div", "");
    pair.append(element("dt", name), element("dd", value));
    detailFields.append(pair);
  }

  const allowed = transitions[order.status] ?? [];
  statusActions.hidden = allowed.length === 0;
  for (const status of allowed) {
    const button = element("button", `Set to ${status}`, "button button-secondary");
    button.type = "button";
    button.addEventListener("click", () => changeStatus(order.id, status));
    statusActions.append(button);
  }
  updateControls();
}

async function showOrder(id) {
  if (busy) return;
  clearNotices();
  const version = ++detailVersion;
  selected = null;
  renderDetails("Loading order details…");

  try {
    const order = await getOrder(id);
    if (version !== detailVersion) return;
    selected = order;
    renderDetails();
  } catch (error) {
    if (version !== detailVersion) return;
    renderDetails("Order details could not be loaded.");
    reportError(error);
  }
}

async function changeStatus(id, status) {
  if (busy) return;
  clearNotices();
  busy = true;
  updateControls();

  try {
    selected = await updateOrderStatus(id, status);
    renderDetails();
    byId("app-status").textContent = `Order ${id} is now ${selected.status}.`;
    await loadOrders();
  } catch (error) {
    selected = null;
    renderDetails("Open the order again to check its current status.");
    reportError(error);
  } finally {
    busy = false;
    updateControls();
  }
}

function formAmounts() {
  const quantity = byId("quantity").valueAsNumber;
  const price = /^(\d{1,5})(?:\.(\d{1,2}))?$/.exec(byId("unit-price").value.trim());
  if (!price || !Number.isInteger(quantity) || quantity < 1 || quantity > 100) return null;

  const cents = Number(price[1]) * 100 + Number((price[2] ?? "").padEnd(2, "0"));
  if (cents < 1 || cents > 1000000) return null;
  return { quantity, unitPriceMinor: cents };
}

function updateTotal() {
  const amounts = formAmounts();
  byId("order-total").value = amounts
    ? formatMoney(amounts.quantity * amounts.unitPriceMinor)
    : "—";
}

form.addEventListener("input", updateTotal);
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (busy) return;
  clearNotices();

  const productCode = byId("product-code").value.trim();
  const amounts = formAmounts();
  if (!/^[A-Z0-9_-]{1,40}$/.test(productCode) || !amounts) {
    byId("app-error").textContent = "Check the product code, quantity, and unit price.";
    return;
  }

  busy = true;
  ++detailVersion;
  updateControls();
  try {
    selected = await createOrder({ productCode, ...amounts });
    form.reset();
    updateTotal();
    renderDetails();
    byId("app-status").textContent = `Order ${selected.id} created.`;
    await loadOrders();
  } catch (error) {
    reportError(error);
  } finally {
    busy = false;
    updateControls();
  }
});

function resetPage() {
  page = 0;
  renderOrders();
}

search.addEventListener("input", resetPage);
filter.addEventListener("change", resetPage);
byId("previous-page").addEventListener("click", () => {
  page = Math.max(0, page - 1);
  renderOrders();
});
byId("next-page").addEventListener("click", () => {
  page += 1;
  renderOrders();
});
refresh.addEventListener("click", () => {
  clearNotices();
  void loadOrders();
});

async function checkHealth() {
  const health = byId("api-health");
  const status = byId("api-health-status");
  if (health.dataset.state === "unknown") {
    health.dataset.state = "checking";
    status.textContent = "Checking API health…";
  }

  let healthy = false;
  try {
    const result = await getHealth();
    healthy = result.status === "ok";
  } catch {
    // Keep health polling separate from order operation messages.
  }

  health.dataset.state = healthy ? "healthy" : "unavailable";
  status.textContent = healthy ? "API healthy" : "API unavailable";
  const checkedAt = byId("api-health-checked-at");
  const now = new Date();
  checkedAt.dateTime = now.toISOString();
  checkedAt.textContent = `Checked ${dateTime.format(now)}`;
  checkedAt.hidden = false;
  window.setTimeout(checkHealth, 15000);
}

updateControls();
void loadOrders();
void checkHealth();
