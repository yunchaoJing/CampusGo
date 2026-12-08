async function request(path, body, method = body === undefined ? 'GET' : 'POST', headers = {}) {
  const options = { method };
  if (body !== undefined) {
    options.headers = { 'Content-Type': 'application/json', ...headers };
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const data = await response.json().catch(() => ({}));
  if (response.ok) return data;
  const field = Array.isArray(data.detail) ? data.detail[0]?.loc?.at(-1) : '';
  const messages = { username: '用户名需为 3～40 个字符。', password: '密码需为 8～128 个字符。' };
  const message = data.error?.message || messages[field]
    || (typeof data.detail === 'string' && data.detail)
    || (response.status === 422 ? '请检查输入内容和时间格式。' : '请求失败，请稍后重试。');
  throw Object.assign(new Error(message), {
    status: response.status, field, code: data.error?.code, details: data.error?.details
  });
}

export const campusApi = {
  capabilities: () => request('/api/capabilities'),
  searchLocation: body => request('/api/location', body),
  getForecast: body => request('/api/weather/forecast', body),
  getRoute: body => request('/api/routes', body),
  previewTrip: (body, key) => request('/api/v3/trips', body, 'POST', { 'Idempotency-Key': key }),
  confirmTrip: (id, body, key) => request(
    '/api/v3/plan-proposals/' + encodeURIComponent(id) + '/confirm', body, 'POST', { 'Idempotency-Key': key }
  ),
  listTrips: cursor => request('/api/v3/trips' + (cursor ? '?cursor=' + encodeURIComponent(cursor) : '')),
  getTrip: id => request('/api/v3/trips/' + encodeURIComponent(id)),
  searchPlaces: body => request('/api/nearby', body),
  recommendOuting: body => request('/api/recommendations', body),
  processUserRequest: body => request('/api/agent', body),
  legacySearch: body => request('/api/location/search', body),
  legacyWeather: body => request('/api/weather', body),
  authenticate: (mode, body) => request(mode === 'register' ? '/api/auth/register' : '/api/auth/login', body),
  account: () => request('/api/auth/me'),
  logout: () => request('/api/auth/logout', {}),
  listPlans: () => request('/api/plans'),
  savePlan: body => request('/api/plans', body),
  deletePlan: id => request('/api/plans/' + encodeURIComponent(id), undefined, 'DELETE')
};
