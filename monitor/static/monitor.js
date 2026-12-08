const get = (id) => document.getElementById(id);
const date = new Intl.DateTimeFormat('zh-CN', {dateStyle: 'short', timeStyle: 'medium', timeZone: 'Asia/Shanghai', hourCycle: 'h23'});
const specLabels = {shape: '机型', ocpus: '计算核心', memory: '内存（GB）', boot: '启动盘（GB）', vpu: '磁盘性能（VPU/GB）'};
let state;
let reachable = true;
let intervalChanged = false;
let refreshing = false;
let runtimeAnchor = null;

function elapsedAt(now) {
  return runtimeAnchor.seconds + (runtimeAnchor.complete ? 0 : (now-runtimeAnchor.at)/1000);
}

function syncRuntime(runtime) {
  if (!runtime) {
    runtimeAnchor = null;
    return;
  }
  const at = performance.now();
  const sameTask = runtimeAnchor?.started_at === runtime.started_at;
  const seconds = sameTask && !runtime.complete ? Math.max(runtime.seconds, elapsedAt(at)) : runtime.seconds;
  runtimeAnchor = {...runtime, seconds, at};
}

function clock() {
  if (runtimeAnchor) {
    const seconds = Math.max(0, Math.floor(elapsedAt(performance.now())));
    const padded = (value) => String(value).padStart(2, '0');
    get('task-runtime').textContent = Math.floor(seconds/86400) + ' 天 ' + padded(Math.floor(seconds/3600)%24) +
      ' 小时 ' + padded(Math.floor(seconds/60)%60) + ' 分 ' + padded(seconds%60) + ' 秒';
  } else {
    get('task-runtime').textContent = '—';
  }
  if (!state || !reachable) return;
  get('service').textContent = state.level === 'success' ? '任务已完成' : state.checking ? '检查中' :
    state.enabled ? '运行中' : state.mode ? '已暂停' : '等待新建任务';
  const left = state.next ? Math.max(0, Math.ceil(state.next-Date.now()/1000)) : null;
  get('next').textContent = !state.enabled || left === null ? '—' : left === 0 ? '即将检查' : `${Math.floor(left/60)} 分 ${left%60} 秒`;
}

function renderSpecs(config) {
  const specs = get('specs');
  const values = Object.keys(specLabels).filter((key) => config[key] !== undefined);
  specs.hidden = !values.length;
  specs.replaceChildren(...values.map((key) => {
    const field = document.createElement('dl');
    const label = document.createElement('dt');
    const value = document.createElement('dd');
    label.textContent = specLabels[key];
    value.textContent = config[key];
    field.append(label, value);
    return field;
  }));
}

function renderEvents(events) {
  const capped = events.filter((item) => item.kind === 'capacity').length;
  const limited = events.filter((item) => item.kind === 'rate').length;
  get('capacity').textContent = capped;
  get('limited').textContent = limited;
  get('share').textContent = capped+limited ? `${(100*limited/(capped+limited)).toFixed(0)}%` : '—';
  const list = get('events');
  const serialized = JSON.stringify(events);
  if (list.dataset.updated === serialized) return;
  const old = list.scrollTop;
  list.replaceChildren(...events.map((item) => {
    const row = document.createElement('li');
    const time = document.createElement('time');
    time.textContent = date.format(new Date(item.at*1000));
    row.append(time, document.createTextNode(item.message));
    return row;
  }));
  if (!events.length) {
    const row = document.createElement('li');
    row.textContent = '暂无日志。';
    list.append(row);
  }
  list.dataset.updated = serialized;
  list.scrollTop = old;
}

async function refresh() {
  if (refreshing) return;
  refreshing = true;
  try {
    const result = await fetch('/api/state', {cache: 'no-store', signal: AbortSignal.timeout(4000)});
    if (!result.ok) throw new Error('Sync failed');
    state = await result.json();
    reachable = true;
    syncRuntime(state.runtime);
    get('recent').textContent = state.message;
    get('checked').textContent = state.updated ? `${date.format(new Date(state.updated*1000))}（北京时间）` : '尚无记录';
    get('frequency').textContent = state.seconds ? (state.seconds%60 === 0 ? `${state.seconds/60} 分钟` : `${state.seconds} 秒`) : '—';
    get('target').textContent = state.mode === 'stack' ? '资源栈模式 · 实例规格由甲骨文资源栈决定' :
      state.mode === 'direct' ? '直接创建模式' : '等待任务配置。';
    renderSpecs(state.specs || {});
    renderEvents(state.events || []);
    if (get('interval') && state.seconds && !intervalChanged) {
      get('unit').value = state.seconds%60 === 0 ? '60' : '1';
      get('quantity').value = state.seconds/Number(get('unit').value);
    }
    clock();
  } catch {
    reachable = false;
    get('service').textContent = '监控服务暂时不可用';
    get('next').textContent = '—';
  } finally {
    refreshing = false;
  }
}

function feedback(message) {
  get('feedback-text').textContent = message;
  if (!get('feedback').open) get('feedback').showModal();
}

async function send(route, payload) {
  const controls = Array.from(document.querySelectorAll('[data-action], #interval button, #task button'));
  controls.forEach((item) => { item.disabled = true; });
  try {
    const response = await fetch(`/manage/${route}`, {method: 'POST', headers: {
      'Content-Type': 'application/json', 'X-Monitor-Action': '1',
    }, body: JSON.stringify(payload), signal: AbortSignal.timeout(35000)});
    const value = await response.json();
    feedback(value.message || '操作请求未能完成。');
    if (response.ok) intervalChanged = false;
    await refresh();
  } catch {
    feedback('操作结果待确认，请先刷新状态。');
  } finally {
    controls.forEach((item) => { item.disabled = false; });
  }
}

function switchMode() {
  for (const label of document.querySelectorAll('label[data-mode]')) {
    label.hidden = label.dataset.mode !== get('mode').value;
    label.querySelector('input,textarea').disabled = label.hidden;
  }
}

get('refresh').addEventListener('click', refresh);
get('mode')?.addEventListener('change', switchMode);
get('interval')?.addEventListener('input', () => { intervalChanged = true; });
get('interval')?.addEventListener('submit', (event) => {
  event.preventDefault();
  send('action', {action: 'interval', interval: Number(get('quantity').value)*Number(get('unit').value)});
});
get('task')?.addEventListener('submit', (event) => {
  event.preventDefault();
  const data = Object.fromEntries(new FormData(event.currentTarget));
  data.interval = Number(data.minutes)*60;
  if (data.mode === 'direct') {
    for (const key of ['ocpus', 'memory', 'boot']) data[key] = Number(data[key]);
    data.public_ip = event.currentTarget.elements.namedItem('public_ip').checked;
  }
  send(event.submitter.value, data);
});
for (const button of document.querySelectorAll('[data-action]')) button.addEventListener('click', () => {
  const action = button.dataset.action;
  if (action === 'run' && !confirm('立即检查目标，并在符合条件时提交创建请求？')) return;
  send('action', {action});
});
refresh();
setInterval(refresh, 5000);
setInterval(clock, 1000);
