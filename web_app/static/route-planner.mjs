const modes = { walking: '步行', transit: '公交' };
const legMessages = {
  NO_ROUTE: '没有查到可用路线。', RATE_LIMITED: '查询次数受限，稍后可重试。',
  AMAP_TIMEOUT: '路线查询超时。', MISSING_AMAP_KEY: '路线服务尚未配置。',
  INVALID_PROVIDER_RESPONSE: '上游路线数据不完整。',
  INSUFFICIENT_TRAVEL_TIME: '预估耗时超过已安排的段间时间。'
};

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function metrics(distance, seconds) {
  const time = seconds < 60 ? seconds + ' 秒' : Math.ceil(seconds / 60) + ' 分钟';
  const length = distance < 1000 ? distance + ' 米' : (distance / 1000).toLocaleString('zh-CN', {
    maximumFractionDigits: 2
  }) + ' 公里';
  return length + ' · 约 ' + time;
}

function legCard(from, to, mode, route, message) {
  const card = element('article', undefined, 'route-leg');
  card.append(element('h4', from + ' → ' + to), element('p', modes[mode] || '交通方式待定', 'muted'));
  if (!route) {
    card.append(element('p', message, 'route-gap'));
    return card;
  }
  const fare = route.cost_cny == null ? '' : ' · ¥' + route.cost_cny;
  card.append(element('p', metrics(route.distance_m, route.duration_s) + fare, 'route-metrics'));
  const steps = element('details');
  steps.append(element('summary', mode === 'transit' ? '查看乘车与换乘' : '查看步行步骤'));
  const list = element('ol', undefined, 'route-steps');
  for (const step of route.steps) {
    const row = element('li');
    row.append(element('strong', step.instruction));
    const transit = step.transit;
    if (transit) {
      const stations = [
        transit.departure_stop && '上车：' + transit.departure_stop,
        transit.arrival_stop && '下车：' + transit.arrival_stop
      ].filter(Boolean);
      if (stations.length) row.append(element('div', stations.join(' · ')));
    }
    row.append(element('small', metrics(step.distance_m, step.duration_s), 'muted'));
    list.append(row);
  }
  steps.append(list);
  card.append(steps);
  return card;
}

function renderItinerary(target, itinerary) {
  const names = new Map(itinerary.stops.map(stop => [stop.id, stop.name]));
  target.replaceChildren(...itinerary.legs.map(leg => legCard(
    names.get(leg.from_stop_id), names.get(leg.to_stop_id),
    leg.transport_mode || leg.requested_mode, leg.route,
    leg.route_status === 'pending' ? '此路段的路线待补充。'
      : legMessages[leg.route_error_code] || '暂未取得此路段的路线。'
  )));
  if (!itinerary.legs.length) {
    target.append(element('p', itinerary.stops.map(stop => stop.name).join(' → '), 'muted'));
  }
}

function point(place) {
  const { latitude, longitude, coordinate_system } = place;
  return { latitude, longitude, coordinate_system };
}

function lookupMessage(error) {
  const wait = error.details?.retry_after_seconds;
  if (error.code === 'RATE_LIMITED' && Number.isFinite(wait) && wait > 0) {
    return '查询次数受限，请约 ' + wait + ' 秒后重试。';
  }
  return legMessages[error.code] || error.message;
}

export function setupRoutePlanner({ api, openAuth }) {
  const $ = id => document.getElementById(id);
  const rows = [];
  const status = $('routeStatus');
  const results = $('routeResults');
  const find = $('findRoutes');
  const preview = $('previewRoutes');
  const confirm = $('confirmRoutes');
  let account = null;
  let proposal = null;
  let previewKey = null;
  let version = 0;
  let savedVersion = 0;
  let cursor = null;
  let busy = false;

  function clearPreview() {
    proposal = null;
    previewKey = null;
    $('routePreview').hidden = true;
    $('routePreviewResults').replaceChildren();
  }

  function invalidate() {
    version++;
    find.disabled = preview.disabled = false;
    status.textContent = '';
    results.replaceChildren();
    clearPreview();
  }

  function labelStops() {
    rows.forEach((row, index) => {
      const first = index === 0;
      const last = index === rows.length - 1;
      const name = first ? '起点' : last ? '终点' : '途经点 ' + index;
      row.label.textContent = name;
      row.search.setAttribute('aria-label', '搜索' + name);
      row.mode.setAttribute('aria-label', name + '出发的交通方式');
      row.mode.parentElement.hidden = last;
      row.remove.hidden = first || last;
      row.remove.setAttribute('aria-label', '移除' + name);
    });
    $('addRouteStop').disabled = rows.length >= 20;
  }

  function addStop(index = rows.length) {
    const root = $('routeStopTemplate').content.firstElementChild.cloneNode(true);
    const part = key => root.querySelector('[data-' + key + ']');
    const row = {
      root, label: part('stop-label'), input: part('keyword'), search: part('search'),
      mode: part('mode'), remove: part('remove'), status: part('stop-status'),
      options: part('options'), place: null, searchVersion: 0
    };
    $('routeStops').insertBefore(root, rows[index]?.root || null);
    rows.splice(index, 0, row);
    labelStops();
    row.input.oninput = () => {
      row.searchVersion++;
      row.place = null;
      row.search.disabled = false;
      row.options.replaceChildren();
      row.status.textContent = '';
      invalidate();
    };
    row.input.onkeydown = event => {
      if (event.key === 'Enter' && !event.isComposing) {
        event.preventDefault();
        if (!row.search.disabled) row.search.click();
      }
    };
    row.mode.onchange = invalidate;
    row.remove.onclick = () => {
      rows.splice(rows.indexOf(row), 1);
      root.remove();
      labelStops();
      invalidate();
      $('addRouteStop').focus();
    };
    row.search.onclick = () => findPlace(row);
    return row;
  }

  async function findPlace(row) {
    const keyword = row.input.value.trim();
    if (!keyword) {
      row.status.textContent = '请输入地点名称。';
      row.input.focus();
      return;
    }
    const active = ++row.searchVersion;
    row.place = null;
    invalidate();
    row.options.replaceChildren();
    row.search.disabled = true;
    row.status.textContent = '正在查找地点…';
    try {
      const { data } = await api.searchLocation({ keyword, city: '深圳' });
      if (active !== row.searchVersion || !row.root.isConnected) return;
      const places = [...data.exact_match, ...data.fuzzy_match];
      row.status.textContent = places.length ? '请选择一个候选地点。' : '没有找到候选地点。';
      for (const place of places) {
        const button = element('button', undefined, 'candidate');
        button.type = 'button';
        button.append(element('strong', place.name));
        if (place.address) button.append(element('span', place.address));
        button.onclick = () => {
          row.place = place;
          row.input.value = place.name;
          row.status.textContent = ['已选 ' + place.name, place.address].filter(Boolean).join(' · ');
          row.options.replaceChildren();
          invalidate();
          row.input.focus();
        };
        row.options.append(button);
      }
    } catch (error) {
      if (active === row.searchVersion) row.status.textContent = lookupMessage(error);
    } finally {
      if (active === row.searchVersion) row.search.disabled = false;
    }
  }

  function chosenStops() {
    const missing = rows.find(row => !row.place);
    if (missing) {
      status.textContent = '请在每一站的候选地点中确认一个地点。';
      missing.input.focus();
      return null;
    }
    return rows.map((row, index) => ({
      name: row.place.name, address: row.place.address || null, coordinates: point(row.place),
      outbound_mode: index < rows.length - 1 ? row.mode.value : null
    }));
  }

  function setBusy(value) {
    busy = value;
    $('routeFields').disabled = value;
    confirm.disabled = value;
  }

  addStop();
  addStop();
  $('addRouteStop').onclick = () => {
    if (rows.length >= 20) return;
    const row = addStop(rows.length - 1);
    invalidate();
    row.input.focus();
  };
  $('routeDate').onchange = invalidate;

  $('routeForm').onsubmit = async event => {
    event.preventDefault();
    if (busy || find.disabled) return;
    const stops = chosenStops();
    if (!stops) return;
    invalidate();
    const active = version;
    find.disabled = true;
    preview.disabled = true;
    let missing = 0;
    for (let i = 0; i < stops.length - 1; i++) {
      const from = stops[i];
      const to = stops[i + 1];
      status.textContent = '正在查询第 ' + (i + 1) + ' 段，共 ' + (stops.length - 1) + ' 段…';
      let route, message;
      try {
        const reply = await api.getRoute({ origin: from.coordinates, destination: to.coordinates, mode: from.outbound_mode });
        route = reply.data.routes[0];
      } catch (error) {
        message = lookupMessage(error);
        missing++;
      }
      if (active !== version) return;
      results.append(legCard(from.name, to.name, from.outbound_mode, route, message));
    }
    find.disabled = preview.disabled = false;
    status.textContent = missing ? '已查询所有路段，部分路线暂不可用。' : '路线查询完成。';
  };

  preview.onclick = async () => {
    if (busy) return;
    const stops = chosenStops();
    if (!stops) return;
    if (!account) {
      status.textContent = '请先登录，再预览并保存行程。';
      openAuth();
      return;
    }
    const owner = account;
    if (proposal) {
      confirm.focus();
      return;
    }
    previewKey ||= crypto.randomUUID();
    const title = [...(stops[0].name + ' → ' + stops.at(-1).name)].slice(0, 100).join('');
    const travelDate = $('routeDate').value;
    setBusy(true);
    status.textContent = '正在生成行程草案…';
    try {
      const { data } = await api.previewTrip({ title, travel_date: travelDate || null, stops }, previewKey);
      if (owner !== account) return;
      proposal = data;
      results.replaceChildren();
      $('routePreviewNote').textContent = travelDate ? travelDate + ' · 等待确认' : '等待确认';
      renderItinerary($('routePreviewResults'), data.candidate);
      $('routePreview').hidden = false;
      status.textContent = '请核对草案和暂缺的路段，再确认保存。';
      setBusy(false);
      confirm.focus();
    } catch (error) {
      if (owner === account) status.textContent = error.message;
    } finally {
      setBusy(false);
    }
  };

  confirm.onclick = async () => {
    if (!proposal || busy) return;
    const owner = account;
    setBusy(true);
    status.textContent = '正在确认并保存…';
    try {
      await api.confirmTrip(proposal.id, {
        preview_token: proposal.preview_token, expected_base_revision_no: proposal.base_revision_no
      }, crypto.randomUUID());
      if (owner !== account) return;
      clearPreview();
      status.textContent = '行程已保存，可在「我的计划」查看。';
      await loadSaved();
    } catch (error) {
      if (owner !== account) return;
      if (error.code === 'PROPOSAL_ALREADY_APPLIED') {
        clearPreview();
        status.textContent = '行程已保存，可在「我的计划」查看。';
        await loadSaved();
      } else {
        if (error.code === 'PROPOSAL_EXPIRED') clearPreview();
        status.textContent = error.message;
      }
    } finally {
      setBusy(false);
    }
  };

  function savedCard(trip) {
    const details = element('details', undefined, 'route-leg');
    details.append(element('summary', [trip.title, trip.travel_date].filter(Boolean).join(' · ')));
    const body = element('div');
    details.append(body);
    let loading = false;
    let loaded = false;
    details.ontoggle = async () => {
      if (!details.open || loaded || loading) return;
      loading = true;
      body.textContent = '正在读取路段…';
      try {
        const { data } = await api.getTrip(trip.id);
        renderItinerary(body, data);
        loaded = true;
      } catch (error) {
        body.textContent = error.message;
      } finally {
        loading = false;
      }
    };
    return details;
  }

  async function loadSaved(more = false) {
    const active = ++savedVersion;
    const list = $('savedTripList');
    const feedback = $('savedTripsStatus');
    const moreButton = $('moreTrips');
    if (!more) {
      list.replaceChildren();
      cursor = null;
    }
    moreButton.hidden = !more;
    moreButton.disabled = true;
    if (!account) return;
    feedback.textContent = '正在读取多地点行程…';
    try {
      const { data } = await api.listTrips(cursor);
      if (active !== savedVersion) return;
      list.append(...data.items.map(savedCard));
      cursor = data.next_cursor;
      feedback.textContent = list.children.length ? '' : '还没有保存多地点行程。';
    } catch (error) {
      if (active === savedVersion) feedback.textContent = error.message;
    } finally {
      if (active === savedVersion) {
        moreButton.hidden = !cursor;
        moreButton.disabled = false;
      }
    }
  }

  $('moreTrips').onclick = () => loadSaved(true);
  return {
    setAccount(name) {
      if (name === account) return;
      account = name;
      clearPreview();
      status.textContent = '';
      $('savedTrips').hidden = !account;
      void loadSaved();
    }
  };
}
