// Steady demo traffic for the local observability stack (k6). Not a load test: the rate is
// kept low so the dashboards show realistic, mostly successful traffic.
//
// Environment: API_URL, KEYCLOAK_URL, RATE (browse requests per second, default 10),
// FAULT_INTERVAL (time between failing requests, default 5m), DURATION (default 24h).
//
// Mix: searches, product and category reads, some 404s and 422s, writes without a token
// (401) and with a token lacking the write role (403), a writer that creates, updates
// and deletes its own products every few seconds, and an occasional 500 (see fault()).
import http from 'k6/http';
import { check, fail, sleep } from 'k6';

const API = `${__ENV.API_URL || 'http://localhost:8000'}/api/v1`;
const READY_URL = `${__ENV.API_URL || 'http://localhost:8000'}/readyz`;
const TOKEN_URL = `${__ENV.KEYCLOAK_URL || 'http://localhost:8080'}/realms/ebag/protocol/openid-connect/token`;
const RATE = Number(__ENV.RATE || 10);
const DURATION = __ENV.DURATION || '24h';
// At the default rates this is about 0.03% of requests: visible in the failed-request panels,
// but well below the 0.1% that the slowest error-budget alert fires at.
const FAULT_INTERVAL = __ENV.FAULT_INTERVAL || '5m';

// Development realm clients (deploy/keycloak/ebag-realm.json): the importer may write, the
// reader may not.
const WRITER = { id: 'ebag-importer', secret: 'local-dev-importer-secret' };
const READER = { id: 'ebag-reader', secret: 'local-dev-reader-secret' };

const CATALOG = {
  Fruit: ['Apple', 'Banana', 'Cherry', 'Mango', 'Pear', 'Plum', 'Orange', 'Kiwi'],
  Vegetables: ['Carrot', 'Potato', 'Tomato', 'Cucumber', 'Pepper', 'Onion', 'Spinach'],
  Dairy: ['Milk', 'Yogurt', 'Butter', 'Cheddar', 'Feta', 'Cream'],
  Bakery: ['Bread', 'Baguette', 'Croissant', 'Bagel', 'Muffin'],
  Drinks: ['Apple Juice', 'Orange Juice', 'Mineral Water', 'Lemonade', 'Iced Tea'],
};
// Search terms: most match something, a few match nothing.
const TERMS = ['apple', 'juice', 'milk', 'bread', 'an', 'ch', 'pe', 'water', 'tea', 'DEMO-FRU', 'xyz', 'quinoa'];
const SORTS = ['relevance', 'price', '-price', 'title', '-created_at'];

export const options = {
  scenarios: {
    browse: {
      executor: 'constant-arrival-rate',
      exec: 'browse',
      rate: RATE,
      timeUnit: '1s',
      duration: DURATION,
      preAllocatedVUs: 5,
      maxVUs: 50,
    },
    write: {
      executor: 'constant-arrival-rate',
      exec: 'write',
      rate: 1,
      timeUnit: '5s',
      duration: DURATION,
      preAllocatedVUs: 1,
      maxVUs: 5,
    },
    fault: {
      executor: 'constant-arrival-rate',
      exec: 'fault',
      rate: 1,
      timeUnit: FAULT_INTERVAL,
      duration: DURATION,
      preAllocatedVUs: 1,
      maxVUs: 1,
    },
  },
  // Keep k6's own metrics small: group URLs by the name tag instead of the full URL.
  systemTags: ['status', 'method', 'name', 'scenario'],
  setupTimeout: '3m',
};

const pick = (list) => list[Math.floor(Math.random() * list.length)];
const json = (token) => ({
  headers: { 'Content-Type': 'application/json', ...(token ? { Authorization: `Bearer ${token}` } : {}) },
});

function fetchToken(client) {
  const response = http.post(
    TOKEN_URL,
    { grant_type: 'client_credentials', client_id: client.id, client_secret: client.secret },
    { tags: { name: 'keycloak token' } },
  );
  if (response.status !== 200) fail(`token request for ${client.id} failed: ${response.status}`);
  return response.json('access_token');
}

// Per VU: tokens are reused until shortly before they expire (realm lifespan: 5 minutes).
const tokens = {};
function token(client) {
  const cached = tokens[client.id];
  if (cached && Date.now() < cached.expires) return cached.value;
  const value = fetchToken(client);
  tokens[client.id] = { value, expires: Date.now() + 4 * 60 * 1000 };
  return value;
}

function waitUntilReady() {
  for (let attempt = 0; attempt < 60; attempt++) {
    const ready = http.get(READY_URL, { tags: { name: 'readyz' } }).status === 200;
    const idp = http.get(TOKEN_URL.replace('/protocol/openid-connect/token', ''), { tags: { name: 'keycloak' } }).status === 200;
    if (ready && idp) return;
    sleep(2);
  }
  fail('API or Keycloak not ready');
}

function getAll(path) {
  return http.get(`${API}${path}?limit=100`, { tags: { name: `GET ${path}` } }).json('items');
}

// Creates the demo categories and products unless they already exist (409 = already there).
export function setup() {
  waitUntilReady();
  const writer = fetchToken(WRITER);

  for (const name of Object.keys(CATALOG)) {
    http.post(`${API}/categories`, JSON.stringify({ name }), { ...json(writer), tags: { name: 'seed category' } });
  }
  const categories = Object.fromEntries(getAll('/categories').map((c) => [c.name, c.id]));

  for (const [category, titles] of Object.entries(CATALOG)) {
    titles.forEach((title, i) => {
      const product = {
        sku: `DEMO-${category.slice(0, 3).toUpperCase()}-${String(i + 1).padStart(3, '0')}`,
        title,
        description: `${title} from the demo catalog`,
        price: (0.5 + ((i * 37) % 120) / 10).toFixed(2),
        category_id: categories[category],
      };
      http.post(`${API}/products`, JSON.stringify(product), { ...json(writer), tags: { name: 'seed product' } });
    });
  }

  return {
    categoryIds: Object.values(categories),
    productIds: getAll('/products').map((p) => p.id),
  };
}

export function browse(data) {
  const roll = Math.random();
  let response;
  if (roll < 0.35) {
    response = http.get(`${API}/products/search?q=${encodeURIComponent(pick(TERMS))}`, {
      tags: { name: 'GET /products/search' },
    });
  } else if (roll < 0.5) {
    const min = Math.floor(Math.random() * 5);
    response = http.get(
      `${API}/products/search?category_id=${pick(data.categoryIds)}&min_price=${min}&max_price=${min + 5}&sort=${pick(SORTS)}`,
      { tags: { name: 'GET /products/search' } },
    );
  } else if (roll < 0.7) {
    response = http.get(`${API}/products/${pick(data.productIds)}`, { tags: { name: 'GET /products/{id}' } });
  } else if (roll < 0.75) {
    // Unknown product: 404.
    response = http.get(`${API}/products/${900000 + Math.floor(Math.random() * 1000)}`, {
      tags: { name: 'GET /products/{id}' },
    });
  } else if (roll < 0.85) {
    response = http.get(`${API}/products?limit=20&offset=${Math.floor(Math.random() * 3) * 20}`, {
      tags: { name: 'GET /products' },
    });
  } else if (roll < 0.95) {
    response = Math.random() < 0.5
      ? http.get(`${API}/categories`, { tags: { name: 'GET /categories' } })
      : http.get(`${API}/categories/${pick(data.categoryIds)}`, { tags: { name: 'GET /categories/{id}' } });
  } else if (roll < 0.98) {
    // Invalid price range: 422.
    response = http.get(`${API}/products/search?min_price=10&max_price=1`, { tags: { name: 'GET /products/search' } });
  } else {
    // Write without a token: 401.
    response = http.post(`${API}/categories`, JSON.stringify({ name: 'Nope' }), {
      ...json(null),
      tags: { name: 'POST /categories' },
    });
  }
  check(response, { 'no server error': (r) => r.status < 500 });
}

export function write(data) {
  // One write in ten comes from a client without the write role: 403.
  if (Math.random() < 0.1) {
    const response = http.post(`${API}/categories`, JSON.stringify({ name: 'Nope' }), {
      ...json(token(READER)),
      tags: { name: 'POST /categories' },
    });
    check(response, { 'reader is refused': (r) => r.status === 403 });
    return;
  }

  // Create, update and delete a product of its own, so the catalog does not grow.
  const writer = token(WRITER);
  const sku = `DEMO-W-${Date.now()}-${__VU}`;
  const created = http.post(
    `${API}/products`,
    JSON.stringify({ sku, title: `Demo item ${sku}`, price: '4.99', category_id: pick(data.categoryIds) }),
    { ...json(writer), tags: { name: 'POST /products' } },
  );
  if (!check(created, { 'product created': (r) => r.status === 201 })) return;
  const id = created.json('id');
  const updated = http.patch(`${API}/products/${id}`, JSON.stringify({ price: '3.99' }), {
    ...json(writer),
    tags: { name: 'PATCH /products/{id}' },
  });
  check(updated, { 'product updated': (r) => r.status === 200 });
  const deleted = http.del(`${API}/products/${id}`, null, { ...json(writer), tags: { name: 'DELETE /products/{id}' } });
  check(deleted, { 'product deleted': (r) => r.status === 204 });
}

// A write that fails on the server: the demo-faults service makes PostgreSQL reject inserts of
// DEMO-FAIL- SKUs (deploy/observability/traffic/faults.sql). The trace shows the failing
// INSERT, and the error log carries the traceback and the trace ID.
export function fault(data) {
  const response = http.post(
    `${API}/products`,
    JSON.stringify({
      sku: `DEMO-FAIL-${Date.now()}`,
      title: 'Demo item that fails',
      price: '1.00',
      category_id: pick(data.categoryIds),
    }),
    { ...json(token(WRITER)), tags: { name: 'POST /products' } },
  );
  check(response, { 'demo fault fails': (r) => r.status === 500 });
}
