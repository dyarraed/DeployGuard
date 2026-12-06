const REQUEST_TIMEOUT_MS = 8000;
const SQLITE_MAX_ID = 9223372036854775807n;

export class ApiError extends Error {
  constructor(message, { status = null, code = "request_failed", requestId = null } = {}) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.requestId = requestId;
  }
}

function orderPath(id) {
  if (typeof id === "number" && !Number.isSafeInteger(id)) {
    throw new TypeError("The order ID cannot be represented safely as a number.");
  }

  const value = String(id);
  if (!/^[1-9]\d{0,18}$/.test(value) || BigInt(value) > SQLITE_MAX_ID) {
    throw new TypeError("Enter a valid positive order ID.");
  }

  return `/orders/${value}`;
}

async function request(path, { method = "GET", body } = {}) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
  const isWrite = method !== "GET";
  let response;

  try {
    const headers = { Accept: "application/json" };
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
    }

    response = await fetch(path, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      mode: "same-origin",
      cache: "no-store",
      redirect: "error",
      signal: controller.signal,
    });

    const requestId = response.headers.get("X-Request-ID");
    const contentType = response.headers.get("Content-Type") ?? "";
    const payload = contentType.toLowerCase().includes("application/json")
      ? await response.json()
      : null;

    if (!response.ok) {
      const error = payload?.error;
      throw new ApiError(
        typeof error?.message === "string" ? error.message : `The API returned HTTP ${response.status}.`,
        {
          status: response.status,
          code: typeof error?.code === "string" ? error.code : "http_error",
          requestId: requestId ?? (typeof error?.request_id === "string" ? error.request_id : null),
        },
      );
    }

    if (payload === null || typeof payload !== "object" || Array.isArray(payload)) {
      throw new ApiError(
        isWrite
          ? "The API response was unreadable. Refresh the orders before retrying."
          : "The API returned an unexpected response.",
        { status: response.status, code: "invalid_response", requestId },
      );
    }

    return payload;
  } catch (error) {
    if (error instanceof ApiError) {
      throw error;
    }

    const timedOut = controller.signal.aborted;
    const message = timedOut
      ? "The API request timed out."
      : response
        ? "The API response could not be read."
        : "The API could not be reached.";
    const code = timedOut ? "timeout" : response ? "invalid_response" : "network_error";

    throw new ApiError(
      isWrite ? `${message} Refresh the orders before retrying.` : message,
      {
        status: response?.status ?? null,
        code,
        requestId: response?.headers.get("X-Request-ID") ?? null,
      },
    );
  } finally {
    clearTimeout(timeout);
  }
}

export function getHealth() {
  return request("/health");
}

export function listOrders({ limit = 100, offset = 0 } = {}) {
  if (!Number.isInteger(limit) || limit < 1 || limit > 100) {
    throw new RangeError("The page size must be an integer between 1 and 100.");
  }
  if (!Number.isSafeInteger(offset) || offset < 0) {
    throw new RangeError("The offset must be a nonnegative safe integer.");
  }

  const query = new URLSearchParams({ limit: String(limit), offset: String(offset) });
  return request(`/orders?${query}`);
}

export function getOrder(id) {
  return request(orderPath(id));
}

export function createOrder({ productCode, quantity, unitPriceMinor }) {
  return request("/orders", {
    method: "POST",
    body: {
      product_code: productCode,
      quantity,
      unit_price_minor: unitPriceMinor,
    },
  });
}

export function updateOrderStatus(id, status) {
  return request(orderPath(id), {
    method: "PATCH",
    body: { status },
  });
}
