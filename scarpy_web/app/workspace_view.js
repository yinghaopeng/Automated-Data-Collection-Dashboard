// Shared navigation and batch results for the workbench.
const resultPane = $('results-pane');
const workbenchViews = [
    ['download', $('download-pane'), $('download-nav')],
    ['results', resultPane, $('results-nav')],
    ['history', $('history-pane'), $('history-nav')],
];

function switchPane(requested = location.hash.slice(1)) {
    const view = workbenchViews.some(([name]) => name === requested) ? requested : 'results';
    for (const [name, pane, button] of workbenchViews) {
        const active = name === view;
        pane.hidden = !active;
        button.setAttribute('aria-pressed', String(active));
    }
    if (location.hash !== '#' + view) location.hash = view;
}
for (const [name, , button] of workbenchViews) {
    button.onclick = () => switchPane(name);
}
window.addEventListener('hashchange', () => switchPane());

const titleBox = el('header', undefined, 'heading');
const textBox = el('div');
const resultTitle = el('h1', '采集结果');
resultTitle.id = 'results-heading';
textBox.append(resultTitle);
let batches = payload.batches || [];
const resultStats = el('div', undefined, 'result-summary');
resultStats.setAttribute('aria-label', '采集统计');
titleBox.append(textBox, resultStats);
resultPane.append(titleBox);

const resultTools=el('div',undefined,'result-tools');
const batchPicker=el('select');batchPicker.setAttribute('aria-label','选择采集批次');
const batchClock = new Intl.DateTimeFormat('zh-CN', {
    year:'numeric', month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', hourCycle:'h23'
});
function batchTime(batch) {
    const timestamp = batch.metadata?.started_at;
    const date = timestamp ? new Date(timestamp) : null;
    if (date && Number.isFinite(date.getTime())) return batchClock.format(date).replaceAll('/', '-');
    const parts = /^batch_(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})/.exec(batch.name);
    return parts ? parts[1] + '-' + parts[2] + '-' + parts[3] + ' ' + parts[4] + ':' + parts[5] : '时间未记录';
}
const datePicker = el('select');
const platformPicker = el('select');
const platformName = key => ({bilibili:'哔哩哔哩', youtube:'YouTube'})[key] || key;
const resultOrigin = row => (platformName(row.platform) || '未知平台') +
    (row.provider === 'wanyi' ? ' · Wanyi' : row.provider === 'bugpk' ? ' · BugPk' : row.provider === 'greenvideo' ? ' · GreenVideo' : row.provider === 'direct' ? ' · 视频直链' : '');
function describeBatch(batch) {
    const time = batchTime(batch);
    const platforms = new Set([...(batch.metadata?.platforms || []),
        ...batch.items.map(item => item.platform)].filter(Boolean));
    const video = batch.items.find(item => item.status === 'accepted' && item.title)
        || batch.items.find(item => item.title);
    const topic = batch.metadata?.keywords?.join('、') || video?.title || '未记录主题';
    return {id:batch.id, day:time.split(' ')[0], time, platforms, topic};
}
let batchIndex = batches.map(describeBatch);
function field(label, control) {
    const wrapper = el('label', undefined, 'batch-field');
    wrapper.append(el('span', label), control);
    return wrapper;
}
function setOptions(select, options) {
    const previous = select.value;
    select.replaceChildren(...options.map(([value, label]) => new Option(label, value)));
    if (options.some(([value]) => value === previous)) select.value = previous;
}
function updateDateOptions() {
    const days = [...new Set(batchIndex.map(entry => entry.day))].sort().reverse();
    setOptions(datePicker, [['','全部日期'], ...days.map(day => [day, day])]);
}
updateDateOptions();
const batchField = field('采集批次', batchPicker);
const singleBatch = el('div', undefined, 'single-batch');
const batchTools = el('div', undefined, 'batch-tools');
batchTools.append(field('采集日期',datePicker),field('采集平台',platformPicker),batchField,singleBatch);
resultPane.append(batchTools);

function updateBatchOptions() {
    const dated = batchIndex.filter(entry => !datePicker.value || entry.day === datePicker.value);
    const platforms = [...new Set(dated.flatMap(entry => [...entry.platforms]))];
    setOptions(platformPicker, [['','全部平台'], ...platforms.map(key => [key,platformName(key)])]);
    const options = dated.filter(entry => !platformPicker.value || entry.platforms.has(platformPicker.value))
        .map(entry => [entry.id, (datePicker.value ? entry.time.split(' ')[1] || entry.time : entry.time)
            + ' · ' + entry.topic]);
    setOptions(batchPicker, options);
    batchField.hidden = options.length <= 1;
    singleBatch.hidden = options.length !== 1;
    singleBatch.textContent = options.length === 1 ? '当前批次 · ' + options[0][1] : '';
}
function refreshBatchFilters() {
    updateBatchOptions();
    selectBatch();
}
datePicker.onchange = refreshBatchFilters;
platformPicker.onchange = refreshBatchFilters;
const resultQuery=el('input');resultQuery.placeholder='搜索本批次视频…';resultQuery.setAttribute('aria-label','搜索采集结果');
const resultStatus=el('select');resultStatus.setAttribute('aria-label','采集状态');
const statuses={accepted:'已通过',excluded:'预检排除',pending:'未下载',running:'进行中',needs_review:'待审核',missing:'文件缺失',download_failed:'下载失败',failed:'失败',quality_failed:'质检未通过',language_rejected:'语言不符',timeout:'超时',size_limit:'容量限制',disk_full:'空间不足'};
let selectedItems = [];
function selectBatch(resetFilters = true) {
    const batch = batches.find(entry => entry.id === batchPicker.value);
    selectedItems = (batch?.items || []).filter(item =>
        !platformPicker.value || item.platform === platformPicker.value);
    const counts = new Map();
    for (const item of selectedItems) {
        counts.set(item.status, (counts.get(item.status) || 0) + 1);
    }
    const options = [['', '全部（' + selectedItems.length + '）']];
    const order = new Set([...Object.keys(statuses), ...counts.keys()]);
    for (const status of order) {
        if (counts.has(status)) {
            options.push([status, (statuses[status] || status) + '（' + counts.get(status) + '）']);
        }
    }
    setOptions(resultStatus, options);
    if (resetFilters) {
        resultStatus.value = '';
        resultQuery.value = '';
    }
    renderVideos();
}
resultTools.append(resultQuery,resultStatus);resultPane.append(resultTools);
const batchActions = el('div', undefined, 'batch-actions');
const checkFiles = el('button', '检查本批次文件', 'primary');
const exportBatch = el('a', '导出批次 CSV');
const runReport = el('a', '查看运行报告 ↗');
runReport.target = '_blank';
runReport.rel = 'noopener noreferrer';
batchActions.append(checkFiles, exportBatch, runReport);
resultPane.append(batchActions);
const actionMessage = el('p', undefined, 'batch-note');
actionMessage.setAttribute('role','status');
resultPane.append(actionMessage);
const serviceBase = location.protocol === 'file:' ? 'http://127.0.0.1:__RELEASE_PORT__' : '';
const checking = new Set();
const checkErrors = new Map();
function showBatchActions(batch) {
    batchActions.hidden = !batch;
    actionMessage.textContent = '';
    if (!batch) return;
    const base = serviceBase + '/batches/' + batch.token + '/';
    exportBatch.href = base + 'results.csv';
    runReport.href = base + 'run_report.json';
    checkFiles.disabled = checking.has(batch.id);
    if (checking.has(batch.id)) actionMessage.textContent = '正在检查整批文件…';
    else if (checkErrors.has(batch.id)) actionMessage.textContent = checkErrors.get(batch.id);
    else if (batch.files_checked_at) {
        const media = batch.items.flatMap(row => row.media);
        const valid = media.filter(m => m.exists).length;
        actionMessage.textContent = '最近检查 ' + new Date(batch.files_checked_at).toLocaleString('zh-CN')
            + ' · 整批 ' + media.length + ' 个文件，' + valid + ' 个路径和大小相符，'
            + (media.length - valid) + ' 个异常。';
    }
}
checkFiles.onclick = async () => {
    const batch = batches.find(b => b.id === batchPicker.value);
    if (!batch || checking.has(batch.id)) return;
    if (location.protocol === 'file:') {
        location.href = serviceBase + '/?batch=' + batch.token + '#results';
        return;
    }
    checking.add(batch.id);
    showBatchActions(batch);
    try {
        const response = await fetch('/api/batches/' + batch.token + '/check', {
            method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'
        });
        if (!response.ok) throw Error();
        Object.assign(batch, await response.json());
        checkErrors.delete(batch.id);
    } catch {
        checkErrors.set(batch.id, '文件检查未完成，请确认本机服务可用后重试。');
    } finally {
        checking.delete(batch.id);
        if (batch.id === batchPicker.value) selectBatch(false);
    }
};
const batchNote = el('p', undefined, 'batch-note');
batchNote.setAttribute('role', 'status');
resultPane.append(batchNote);
const batchDetails = el('details', undefined, 'batch-note');
const batchId = el('span');
batchDetails.append(el('summary', '批次编号'), batchId);
resultPane.append(batchDetails);

const resultsLayout = el('div', undefined, 'results-layout');
const preview = el('section', undefined, 'result-preview');
preview.setAttribute('aria-label', '素材预览');
preview.tabIndex = -1;
const queue = el('aside', undefined, 'batch-queue');
const queueTitle = el('h2', '批次素材');
queueTitle.id = 'queue-heading';
queue.setAttribute('aria-labelledby', queueTitle.id);
const queueList = el('div', undefined, 'queue-list');
queue.append(queueTitle, queueList);
resultsLayout.append(preview, queue);
resultPane.append(resultsLayout);
const allEmpty = el('div', '', 'empty');
resultPane.append(allEmpty);
const queueButtons = new Map();
let activeBatchId;
let activeItem;

function formatDuration(seconds) {
    if (seconds == null || String(seconds).trim() === '' || !Number.isFinite(Number(seconds)) || seconds < 0) return '—';
    const total = Math.floor(Number(seconds));
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor(total / 60) % 60;
    const pad = value => String(value).padStart(2, '0');
    return (hours ? hours + ':' + pad(minutes) : minutes) + ':' + pad(total % 60);
}
function mediaPreview(media, title) {
    const section = el('section', undefined, 'preview-media');
    const video = el('video');
    video.controls = true;
    video.playsInline = true;
    video.setAttribute('aria-label', '播放 ' + title);
    video.preload = 'metadata';
    video.src = location.protocol.startsWith('http') ? '/media/' + media.media_id : media.href;
    const {width, height, duration_seconds} = media.quality || {};
    const hasSize = Number(width) > 0 && Number(height) > 0;
    const metrics = el('dl', undefined, 'video-metrics');
    for (const [label, value] of [
        ['时长', formatDuration(duration_seconds)],
        ['分辨率', hasSize ? width + ' × ' + height : '—'],
        ['文件大小', Number.isFinite(media.bytes) ? (media.bytes / 1048576).toFixed(2) + ' MB' : '—']
    ]) {
        const field = el('div');
        const reading = el('dd', value);
        if (label === '分辨率' && hasSize) {
            const aspect = Number(width) / Number(height);
            reading.append(el('small', aspect === 1 ? '方形' : aspect > 1 ? '横屏' : '竖屏'));
        }
        field.append(el('dt', label), reading);
        metrics.append(field);
    }
    const file = el('a', '打开视频 ↗', 'media-link');
    file.href = video.src;
    file.target = '_blank';
    file.rel = 'noreferrer';
    section.append(video, metrics, file);
    return section;
}
function resultStatusBadge(item) {
    const badge = el('span', statuses[item.status] || item.status, 'badge');
    if (item.status === 'accepted') badge.dataset.tone = 'success';
    if (item.status === 'needs_review') badge.dataset.tone = 'warning';
    if (['missing', 'download_failed', 'failed', 'quality_failed', 'timeout', 'disk_full'].includes(item.status)) {
        badge.dataset.tone = 'error';
    }
    return badge;
}
function renderResultSummary() {
    const fileCount = selectedItems.filter(row => row.status === 'accepted')
        .reduce((count, row) => count + row.media.filter(media => media.exists).length, 0);
    const metrics = [
        ['已登记批次', batches.length],
        ['本批次候选', selectedItems.length],
        ['已通过项目', selectedItems.filter(row => row.status === 'accepted').length],
        ['可用媒体文件', fileCount, 'is-available']
    ];
    resultStats.replaceChildren();
    for (const [label, count, modifier] of metrics) {
        const stat = el('div', undefined, 'stat');
        if (modifier) stat.classList.add(modifier);
        stat.append(el('span', label), el('strong', String(count)));
        resultStats.append(stat);
    }
}
function buildVideoCard(row) {
    const title = row.title || '未命名';
    const card = el('article', undefined, 'video-card');
    const header = el('header', undefined, 'video-title');
    const head = el('div', undefined, 'video-head');
    head.append(el('span', resultOrigin(row), 'muted'), resultStatusBadge(row));
    header.append(head, el('h2', title));
    card.append(header);

    const available = row.media.filter(media => media.exists);
    if (available.length) {
        for (const media of available) card.append(mediaPreview(media, title));
    } else {
        const fallback = {
            excluded:'该候选未通过预检',
            missing:'记录的媒体文件当前不可用'
        };
        card.append(el('div', fallback[row.status] || '尚无可播放媒体', 'no-video'));
    }

    const body = el('div', undefined, 'video-body');
    if (row.url && /^https?:\/\//i.test(row.url)) {
        const origin = el('a', '查看来源 ↗');
        origin.href = row.url;
        origin.target = '_blank';
        origin.rel = 'noreferrer';
        body.append(origin);
    }
    for (const media of row.media.filter(entry => entry.file_issue)) {
        body.append(el('p', media.file_issue + ' · ' + media.path));
    }
    if (row.reason) body.append(el('p', '说明 · ' + row.reason));
    if (row.reused) body.append(el('p', '本项复用之前批次的文件。'));

    const key = norm(row.title || '');
    const exact = records.filter(record => record.key === key);
    const near = exact.length ? [] : records.filter(record =>
        Math.min(key.length, record.key.length) >= 3 && (key.includes(record.key) || record.key.includes(key))
    ).slice(0, 3);
    const matches = el('div', undefined, 'match-list');
    const matchLabel = exact.length ? '历史有同名记录' : near.length
        ? '可能关联的历史名称' : '未匹配到历史名称';
    matches.append(el('span', matchLabel, 'muted'));
    for (const record of [...exact, ...near]) {
        const button = el('button', record.name);
        button.onclick = () => detail(record);
        matches.append(button);
    }
    body.append(matches);
    card.append(body);
    return card;
}
function showResult(row) {
    for (const [item, button] of queueButtons) {
        button.setAttribute('aria-pressed', String(row === item));
    }
    if (activeItem === row) return;
    for (const video of preview.querySelectorAll('video')) video.pause();
    activeItem = row;
    preview.replaceChildren(...(row ? [buildVideoCard(row)] : []));
}
function renderVideos() {
    const batch = batches.find(entry => entry.id === batchPicker.value);
    const previous = activeBatchId === batch?.id ? activeItem : undefined;
    activeBatchId = batch?.id;
    batchDetails.hidden = !batch;
    showBatchActions(batch);
    renderResultSummary();

    const query = norm(resultQuery.value);
    const status = resultStatus.value;
    const filtered = selectedItems.filter(row =>
        (!query || norm(row.title || '').includes(query)) && (!status || row.status === status)
    );
    batchId.textContent = batch?.name || '';
    batchNote.textContent = batch ? '显示 ' + filtered.length + ' / ' + selectedItems.length + ' 项' : '';
    batchNote.hidden = !batch;
    allEmpty.hidden = filtered.length > 0;
    allEmpty.textContent = batch ? '没有符合筛选条件的采集结果。' : '所选范围内暂无已登记批次。';
    resultsLayout.hidden = filtered.length === 0;

    queueButtons.clear();
    queueList.replaceChildren();
    for (const row of filtered) {
        const button = el('button', undefined, 'queue-item');
        button.type = 'button';
        button.append(el('span', row.title || '未命名', 'queue-title'));
        const statusLine = el('span', undefined, 'queue-status');
        statusLine.append(el('span', resultOrigin(row)), resultStatusBadge(row));
        button.append(statusLine);
        button.onclick = () => {
            showResult(row);
            if (matchMedia('(max-width: 850px)').matches) preview.focus();
        };
        queueButtons.set(row, button);
        queueList.append(button);
    }
    const current = previous && filtered.find(row => row === previous || (previous.id && row.id === previous.id));
    showResult(current || filtered.find(row => row.media.some(media => media.exists)) || filtered[0]);
}
batchPicker.onchange = () => selectBatch();
resultQuery.oninput = renderVideos;
resultStatus.onchange = renderVideos;
if(payload.batch_errors?.length)resultPane.append(el('p','部分批次无法导入：'+payload.batch_errors.join('；'),'batch-note'));
refreshBatchFilters();
const linkedBatch = batches.find(b => b.token === new URLSearchParams(location.search).get('batch'));
if (linkedBatch) {
    batchPicker.value = linkedBatch.id;
    selectBatch();
}
switchPane();

$('add-history').onclick = () => {
    if (location.protocol === 'file:') {
        location.href = 'http://127.0.0.1:__RELEASE_PORT__/#history';
        return;
    }
    const form = $('entry-form');
    form.reset();
    form.elements.namedItem('name').value = $('search').value.trim();
    $('entry-dialog').showModal();
};
$('entry-cancel').onclick = () => $('entry-dialog').close();
$('entry-form').onsubmit = async event => {
    event.preventDefault();
    const form = event.currentTarget;
    const data = Object.fromEntries(new FormData(form));
    if (!data.name.trim()) {
        $('entry-message').textContent = '请输入名称。';
        return;
    }
    const save = form.querySelector('button');
    save.disabled = true;
    try {
        const response = await fetch('/api/history', {method:'POST',
            headers:{'Content-Type':'application/json'}, body:JSON.stringify(data)});
        if (!response.ok) throw Error();
        sessionStorage.setItem('saved-history-name',data.name.trim());
        location.reload();
    } catch {
        $('entry-message').textContent = '保存失败，请检查本机服务后重试。';
        save.disabled = false;
    }
};
if (location.protocol === 'http:') {
    const saved = sessionStorage.getItem('saved-history-name');
    if (saved) {
        sessionStorage.removeItem('saved-history-name');
        $('search').value = saved;
        filter();
        $('result-count').prepend('已保存 · ');
    }
}

function setRecordMode(mode) {
    $('record-actions').hidden = mode !== 'view';
    $('record-form').hidden = mode !== 'edit';
    $('delete-prompt').hidden = mode !== 'delete';
    $('detail-fields').hidden = mode === 'edit';
    $('detail').querySelector('.detail-note').hidden = mode !== 'view';
    $('record-error').textContent = '';
}
function writableDetail() {
    if (location.protocol !== 'file:') return true;
    location.href = 'http://127.0.0.1:__RELEASE_PORT__/?record=' + selectedRecord.id + '#history';
    return false;
}
$('record-edit').onclick = () => {
    if (!writableDetail()) return;
    const inputs = $('record-form').elements;
    inputs.namedItem('name').value = selectedRecord.name;
    for (const field of ['categories','sources','notes']) {
        inputs.namedItem(field).value = (selectedRecord[field] || []).join('\n');
    }
    setRecordMode('edit');
    inputs.namedItem('name').focus();
};
$('record-delete').onclick = () => {
    if (!writableDetail()) return;
    $('delete-message').textContent = '从历史目录删除《' + selectedRecord.name + '》？本地视频会保留。';
    setRecordMode('delete');
};
document.querySelectorAll('.record-cancel').forEach(b => b.onclick = () => setRecordMode('view'));

async function postRecord(id, action, data) {
    const response = await fetch('/api/history/' + id + '/' + action, {
        method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(data)
    });
    if (!response.ok) throw Error(response.status === 409 ? await response.text() :
        '保存失败，请检查字段长度及本机服务。');
}
const undoWindowMs = 15000;
async function saveRecord(action, data, button) {
    const record = selectedRecord;
    button.disabled = true;
    try {
        await postRecord(record.id, action, {...data, original:record});
        if (action === 'delete') {
            sessionStorage.setItem('deleted-history',JSON.stringify({id:record.id,name:record.name,expiresAt:Date.now() + undoWindowMs}));
        } else {
            sessionStorage.setItem('saved-history-name',data.name.trim());
        }
        history.replaceState(null, '', location.pathname + '#history');
        location.reload();
    } catch (error) {
        $('record-error').textContent = error.message;
    } finally {
        button.disabled = false;
    }
}
$('record-form').onsubmit = event => {
    event.preventDefault();
    const form = event.currentTarget;
    const data = Object.fromEntries(new FormData(form));
    for (const field of ['categories','sources','notes']) data[field] = data[field].split('\n');
    saveRecord('edit', data, form.querySelector('button'));
};
$('confirm-delete').onclick = () => saveRecord('delete', {}, $('confirm-delete'));

if (location.protocol === 'http:') {
    // Carry the notification through the save reload exactly once.
    const pending = sessionStorage.getItem('deleted-history');
    sessionStorage.removeItem('deleted-history');
    let deleted;
    try {
        deleted = JSON.parse(pending);
    } catch {
        deleted = null;
    }
    const remaining = deleted?.expiresAt - Date.now();
    if (remaining > 0 && remaining <= undoWindowMs && location.hash === '#history'
        && !records.some(r => r.id === deleted.id)) {
        const banner = $('history-feedback');
        banner.hidden = false;
        banner.textContent = '已删除《' + deleted.name + '》。 ';
        const undo = el('button','撤销删除');
        const dismiss = el('button','关闭提示');
        banner.append(undo, dismiss);
        function hideBanner() {
            clearTimeout(timer);
            banner.hidden = true;
            banner.replaceChildren();
            window.removeEventListener('hashchange', hideBanner);
        }
        const timer = setTimeout(hideBanner, remaining);
        dismiss.onclick = hideBanner;
        window.addEventListener('hashchange', hideBanner);
        undo.onclick = async () => {
            if (Date.now() >= deleted.expiresAt) {
                hideBanner();
                return;
            }
            undo.disabled = true;
            try {
                await postRecord(deleted.id, 'restore', {});
                sessionStorage.setItem('saved-history-name',deleted.name);
                location.reload();
            } catch (error) {
                banner.append(el('span',error.message));
                undo.disabled = false;
            }
        };
    }
    const requested = new URLSearchParams(location.search).get('record');
    const current = requested && records.find(r => r.id === requested);
    if (current) detail(current);
}

function syncBatchList(incoming) {
    if (JSON.stringify(batches) === JSON.stringify(incoming)) return;
    const previousId = batchPicker.value;
    const previous = batches.find(batch => batch.id === previousId);
    batches = incoming;
    batchIndex = batches.map(describeBatch);
    updateDateOptions();
    updateBatchOptions();
    const selected = batches.find(batch => batch.id === batchPicker.value);
    if (previous && selected && JSON.stringify(previous) === JSON.stringify(selected)) {
        // A different batch changed. Leave the current video elements and playback alone.
        renderResultSummary();
    } else {
        selectBatch(previousId !== batchPicker.value);
    }
}

// Refresh both panes in place. Open dialogs keep their original record for conflict checks.
if (location.protocol === 'http:') {
    let etag = '';
    let fetchingWorkspace = false;
    async function syncWorkspace() {
        if (fetchingWorkspace || document.hidden) return;
        fetchingWorkspace = true;
        try {
            const response = await fetch('/api/workspace', {
                cache:'no-store', headers:etag ? {'If-None-Match':etag} : {}
            });
            if (!response.ok || response.status === 304) return;
            const catalog = await response.json();
            if (checking.size) return;
            records = catalog.records;
            syncBatchList(catalog.batches);
            Object.assign(payload, catalog);
            renderCatalogSummary();
            render();
            updateLookup();
            etag = response.headers.get('ETag') || '';
        } catch {
            // The local service may be restarting. Keep the displayed data until it responds.
        } finally {
            fetchingWorkspace = false;
        }
    }
    setInterval(syncWorkspace, 5000);
    document.addEventListener('visibilitychange', syncWorkspace);
    window.addEventListener('focus', syncWorkspace);
    syncWorkspace();
}


// Platform search and selected downloads.
(() => {
    const pane = $('download-pane');
    const form = $('download-search-form');
    const linkForm = $('download-link-form');
    const urls = linkForm.elements.urls;
    const provider = linkForm.elements.provider;
    const usesWanyi = () => provider.value === 'wanyi';
    const usesBug = () => provider.value === 'bugpk';
    const usesGreen = () => provider.value === 'greenvideo';
    const usesDirect = () => provider.value === 'direct';
    const mediaTitle = linkForm.elements.media_title;
    const defaultNote = $('link-note').textContent, nativeHint = urls.placeholder;
    const helpTip = $('media-tip').textContent;
    let directFromBug = false;
    function displayProvider() {
        linkForm.dataset.provider = provider.value;
        $('media-help').hidden = !usesGreen() && !usesBug() && !usesDirect();
        $('media-switch').hidden = !usesGreen() && !usesBug();
        const bugSite = usesBug() || (usesDirect() && directFromBug);
        $('media-site').href = bugSite ? 'https://sv.bugpk.com/' : 'https://greenvideo.cc/';
        $('media-site').textContent = bugSite ? '打开 BugPk ↗' : '打开 GreenVideo ↗';
        $('media-tip').textContent = usesBug() ? '如解析失败，可在官网获取视频地址后改用直链。' : helpTip;
        $('media-title').hidden = !usesDirect();
        linkStart.textContent = usesDirect() ? '直接下载' : '解析并下载';
        linkPreview.textContent = usesDirect() ? '检测直链' : '仅解析';
        if (usesWanyi()) {
            $('link-note').textContent = '在服务器上解析抖音和小红书的公开单条视频。默认跳过历史重复。预览保留 30 分钟，下载后核验画质。';
            urls.placeholder = '粘贴链接或分享文案，两个平台可混合输入，每行一条\n抖音支持视频页、精选页和短链\n小红书请复制完整分享链接，保留问号后的参数';
            linkForm.elements.min_height.options[0].textContent = '解析源画质';
            return;
        }
        if (usesBug()) {
            $('link-note').textContent = '仅支持公开的抖音单条视频。提交后会将视频链接发送给 BugPk，请确认有权下载。默认跳过历史重复，下载后核验实际画质。';
            urls.placeholder = '粘贴抖音分享文案或视频链接，每行一条\nhttps://v.douyin.com/…/\nhttps://www.douyin.com/video/…';
            linkForm.elements.min_height.options[0].textContent = '最高可用';
            return;
        }
        if (usesDirect()) {
            $('link-note').textContent = '仅下载有权保存的 MP4 或 WebM。直链仅供服务器使用，请保留全部参数。检测通过后请尽快下载，链接失效时重新复制。';
            urls.placeholder = '粘贴播放器的 HTTPS 视频直链，每行一条\n请勿粘贴抖音分享页或解析页地址';
            linkForm.elements.min_height.options[0].textContent = '原始画质';
            return;
        }
        $('link-note').textContent = usesGreen()
            ? '提交后会将原始链接发送给 GreenVideo，请只粘贴有权下载的公开链接。默认跳过同平台同名视频，下载后核验画质。YouTube 和 B 站分 P 请用自有解析。'
            : defaultNote;
        urls.placeholder = usesGreen()
            ? '粘贴公开的视频分享链接，每行一条\n支持混合提交，实际结果以 GreenVideo 返回为准'
            : nativeHint;
        linkForm.elements.min_height.options[0].textContent = usesGreen() ? '网站提供画质' : '最高可用';
    }
    const linkStart = $('link-start'), linkPreview = $('link-preview');
    const keywordTab = $('keyword-mode'), linkTab = $('link-mode');
    let linkMode = false, linkEdited = false, lastLinkId = '';
    let tabVersion = 0;
    const saved = new Map();
    try { lastLinkId = sessionStorage.getItem('manual_link_id') || ''; } catch {}
    const platformInputs = Array.from(form.querySelectorAll('input[name="platform"]'));
    const platforms = {
        youtube: {name:'YouTube', watch:'https://www.youtube.com/watch?v='},
        bilibili: {name:'Bilibili', watch:'https://www.bilibili.com/video/'},
        greenvideo: {name:'GreenVideo'},
        bugpk: {name:'BugPk'},
        wanyi: {name:'Wanyi'},
        direct: {name:'视频直链'},
    };
    const searchButton = $('download-search-submit');
    const downloadButton = $('download-start');
    const selectAll = $('download-select-all');
    const rows = $('download-candidate-rows');
    const connection = $('download-connection-status');
    const submitStatus = $('download-submit-status');
    const selected = new Set();
    const checkboxes = new Map();
    const active = task => task?.status === 'queued' || task?.status === 'running';
    let search = null;
    let searchVersion = '';
    let available = new Set();
    let providers = new Set();
    let formTouched = false;
    let polling = false;
    let postingSearch = false;
    let postingDownload = false;
    const taskPanels = new Map();
    let taskVersion = '';

    function checkedPlatforms() {
        return platformInputs.filter(input => input.checked && available.has(input.value)).map(input => input.value);
    }

    function syncSelection() {
        const posting = postingSearch || postingDownload;
        keywordTab.disabled = linkTab.disabled = posting;
        linkStart.disabled = linkPreview.disabled = posting || !linkMode || active(search) ||
            !urls.value.trim() || !providers.has(provider.value);
        for (const field of [urls, provider, mediaTitle, $('media-switch'), linkForm.elements.force, linkForm.elements.min_height]) {
            field.disabled = posting || (linkMode && active(search));
        }
        selectAll.disabled = checkboxes.size === 0 || postingDownload;
        selectAll.checked = checkboxes.size > 0 && selected.size === checkboxes.size;
        selectAll.indeterminate = selected.size > 0 && selected.size < checkboxes.size;
        for (const [id, checkbox] of checkboxes) {
            checkbox.checked = selected.has(id);
            checkbox.disabled = postingDownload;
        }
        $('download-selection-count').textContent = '已选 ' + selected.size + ' 项';
        downloadButton.disabled = postingDownload || postingSearch || selected.size === 0;
        searchButton.disabled = linkMode || postingSearch || postingDownload || active(search) || checkedPlatforms().length === 0;
        for (const input of platformInputs) {
            input.disabled = postingSearch || !available.has(input.value);
        }
    }

    function renderStatus(notice) {
        const statuses = linkMode ? {queued:'解析排队中', running:'正在解析链接', failed:'解析失败'}
            : {queued:'检索排队中', running:'正在检索和预检', failed:'检索失败'};
        const parts = (search?.platforms || []).map(platform => {
            const source = search.sources[platform];
            const name = platforms[platform].name;
            const status = statuses[source.status] || ((source.candidates?.length || 0) + (linkMode ? ' 项解析结果' : ' 项候选'));
            const message = source.message?.startsWith(name + ' ') ? source.message.slice(name.length + 1) : source.message;
            return name + ' · ' + status + (message ? ' · ' + message : '');
        });
        const text = notice || parts.join('　|　') || (!(linkMode ? providers.size : available.size) ? (linkMode ? '当前未启用链接解析渠道' : '当前工作台未启用检索')
            : !linkMode ? '输入关键词开始检索' : usesDirect() ? '视频直链 · 服务器直接下载，完成后核验画质'
            : usesWanyi() ? 'Wanyi · 抖音和小红书视频，可混合提交'
            : usesBug() ? 'BugPk · 解析抖音短链和视频页，下载到服务器'
            : usesGreen() ? 'GreenVideo · 解析公开分享链接，下载到服务器'
            : '粘贴视频链接，自动识别 YouTube 和 Bilibili');
        if (connection.textContent !== text) connection.textContent = text;
    }

    function renderSearch(job, notice) {
        if (search?.id !== job?.id) selected.clear();
        search = job;
        renderStatus(notice);
        const candidates = (job?.platforms || []).flatMap(platform =>
            (job.sources[platform].candidates || []).map(item => ({...item, platform}))
        );
        const version = JSON.stringify(candidates);
        if (version === searchVersion) {
            syncSelection();
            if (!candidates.length) renderEmpty(job);
            return;
        }
        searchVersion = version;
        const notes = {
            passed: ['可下载', 'success'],
            gv_ready: ['已解析', 'success'],
            bp_ready: ['可下载', 'success'],
            wy_ready: ['可下载', 'success'],
            wy_nonvideo: ['非单条视频', 'warning'],
            wy_timeout: ['解析超时', 'error'],
            wy_quality: ['画质未达要求', 'warning'],
            wy_unavailable: ['解析失败', 'error'],
            wy_changed: ['视频不匹配', 'warning'],
            wy_media: ['视频流不可用', 'error'],
            wy_env: ['环境不可用', 'error'],
            bp_nonvideo: ['图集或实况', 'warning'],
            bp_unavailable: ['未解析到视频', 'warning'],
            bp_timeout: ['解析超时', 'error'],
            bp_limit: ['访问受限', 'warning'],
            bp_failed: ['接口异常', 'error'],
            bp_changed: ['视频不匹配', 'warning'],
            bp_media: ['视频地址不可用', 'error'],
            direct_ready: ['直链可用', 'success'],
            direct_invalid: ['非视频直链', 'warning'],
            direct_expired: ['失效或被拒绝', 'warning'],
            direct_failed: ['无法读取', 'error'],
            direct_timeout: ['读取超时', 'error'],
            gv_repeat: ['本轮重复', 'warning'],
            gv_paused: ['平台暂停解析', 'warning'],
            gv_check: ['访问受限', 'warning'],
            gv_stopped: ['本批次已停止', 'warning'],
            gv_part: ['请用自有解析', 'warning'],
            gv_ambiguous: ['多视频链接', 'warning'],
            gv_timeout: ['解析超时', 'error'],
            gv_unavailable: ['未解析到视频', 'error'],
            gv_unsafe: ['非公开地址', 'error'],
            selectable: ['待选分 P', ''],
            submitted: ['已提交', 'success'],
            history: ['历史已下载', 'warning'],
            invalid_part: ['分 P 不存在', 'error'],
            unbounded: ['无固定时长', 'warning'],
            proxy_error: ['代理未连接', 'error'],
            skipped_duration: ['时长不足', 'warning'],
            skipped_resolution: ['画质未达要求', 'warning'],
            skipped_fps: ['帧率未达要求', 'warning'],
            failed_metadata: ['预检失败', 'error'],
            login_required: ['需要登录', 'warning'],
            check_limited: ['稍后重试', 'warning'],
            runtime_error: ['解析异常', 'error'],
        };
        const usable = new Set(candidates.filter(item => item.action === 'passed' || (linkMode && ['selectable','gv_ready','bp_ready','wy_ready','direct_ready'].includes(item.action)))
            .map(item => item.platform + ':' + item.id));
        for (const key of selected) {
            if (!usable.has(key)) selected.delete(key);
        }
        checkboxes.clear();
        rows.replaceChildren();
        for (const item of candidates) {
            const key = item.platform + ':' + item.id;
            const source = platforms[item.platform];
            const row = el('tr');
            const titleCell = el('td');
            const title = el('div', undefined, 'download-candidate-title');
            const checkbox = el('input', undefined, 'download-pane-checkbox');
            checkbox.type = 'checkbox';
            checkbox.disabled = !usable.has(key);
            const origin = item.source ? platformName(item.source) : source.name;
            checkbox.setAttribute('aria-label', '选择 ' + origin + ' · ' + (item.page ? 'P' + item.page + ' ' : '') + item.title);
            if (!checkbox.disabled) {
                checkboxes.set(key, checkbox);
                checkbox.addEventListener('change', () => {
                    if (checkbox.checked) selected.add(key);
                    else selected.delete(key);
                    syncSelection();
                });
            }
            const link = el(item.provider === 'direct' ? 'span' : 'a', item.title);
            if (item.provider !== 'direct') link.href = linkMode ? item.url : source.watch + encodeURIComponent(item.id);
            if (item.size) link.append(el('span', ' · ' + transferSize(item.size), 'muted'));
            if (item.provider === 'greenvideo' && item.title.endsWith(item.id.slice(0,10))) {
                link.textContent = item.url.split('?')[0];
            }
            link.target = '_blank';
            link.rel = 'noopener noreferrer';
            title.append(checkbox);
            if (item.page) title.append(el('span', 'P' + item.page, 'link-part'));
            title.append(link);
            titleCell.append(title);
            const [label, tone] = notes[item.action] || ['未通过预检', 'warning'];
            const status = el('td');
            const badge = el('span', label, 'badge');
            badge.dataset.tone = tone;
            status.append(badge);
            if (['gv_check','bp_unavailable','bp_limit','bp_timeout','bp_failed','bp_media'].includes(item.action)) {
                const retry = el('button', '改用直链', 'media-retry');
                retry.type = 'button';
                retry.onclick = () => useDirect(item);
                status.append(retry);
            }
            const duration = formatDuration(item.duration_seconds) + (item.parts > 1 ? ' · ' + item.parts + ' P' : '');
            const quality = item.height > 0 ? (item.parts > 1 ? '首 P ' : '') + item.height + 'p'
                : item.action === 'selectable' ? '选后预检'
                : item.provider && ['submitted','gv_ready','bp_ready','wy_ready','direct_ready'].includes(item.action) ? '下载后核验' : '—';
            const sourceCell = el('td', origin, 'download-source');
            if (item.provider === 'greenvideo') sourceCell.append(el('span', 'GreenVideo', 'link-provider'));
            if (item.provider === 'wanyi') sourceCell.append(el('span', 'Wanyi', 'link-provider'));
            if (item.provider === 'bugpk') sourceCell.append(el('span', 'BugPk', 'link-provider'));
            if (item.provider === 'direct') sourceCell.append(el('span', '视频直链', 'link-provider'));
            row.append(titleCell, sourceCell, el('td', duration), el('td', quality), status);
            rows.append(row);
        }
        $('download-candidate-count').textContent = linkMode
            ? candidates.length + ' 项 · ' + checkboxes.size + ' 项可选'
            : candidates.length + ' 项候选' + (candidates.length ? ' · ' + checkboxes.size + ' 项可下载' : '');
        const empty = $('download-candidates-empty');
        empty.hidden = candidates.length > 0;
        if (!candidates.length) renderEmpty(job);
        syncSelection();
    }

    function renderEmpty(job) {
        if (linkMode) {
            if (usesWanyi()) {
                $('download-candidates-empty').textContent = active(job) ? '正在解析链接并试读视频流'
                    : job ? '没有取得视频，请检查链接' : '解析后可查看抖音和小红书视频并勾选下载';
                return;
            }
            if (usesBug()) {
                $('download-candidates-empty').textContent = active(job) ? '正在解析抖音视频并试读视频流'
                    : job ? '未取得解析结果，请检查链接' : '解析后可查看视频信息并勾选下载';
                return;
            }
            if (usesDirect()) {
                $('download-candidates-empty').textContent = active(job) ? '服务器正在试读视频直链'
                    : job ? '未取得检测结果，请检查链接' : '检测后可在这里选择视频，也可以直接下载';
                return;
            }
            $('download-candidates-empty').textContent = active(job) ? '正在读取视频信息和分 P 列表'
                : job ? '没有解析到视频，请检查链接后重试' : '解析后可在这里查看视频、选择分 P';
            return;
        }
        $('download-candidates-empty').textContent = active(job) ? '等待候选和预检结果'
            : job?.status === 'failed' ? '本次检索未能取得候选视频'
                : job ? '没有找到符合条件的候选视频' : '暂无候选视频';
    }

    function makeDownloadPanel() {
        const entry = el('li', undefined, 'download-job');
        const details = el('details', undefined, 'download-job-details');
        const summary = el('summary', undefined, 'download-job-summary');
        const heading = el('div');
        const name = el('strong');
        const counts = el('span', undefined, 'download-job-counts');
        const badge = el('span', undefined, 'badge');
        heading.append(name, counts);
        summary.append(heading, badge);
        const videos = el('ol', undefined, 'download-job-videos');
        videos.setAttribute('aria-label', '逐条下载进度');
        const footer = el('div', undefined, 'download-job-footer');
        const message = el('p');
        const link = el('a', '查看采集结果');
        footer.append(message, link);
        details.append(summary, videos, footer);
        entry.append(details);
        return {entry, details, name, counts, badge, videos, footer, message, link, rows: new Map()};
    }

    function makeDownloadRow() {
        const entry = el('li', undefined, 'download-video');
        const heading = el('div', undefined, 'download-video-line');
        const name = el('strong');
        const badge = el('span', undefined, 'badge');
        heading.append(name, badge);
        const track = el('div', undefined, 'download-progress-track');
        track.setAttribute('role', 'progressbar');
        track.setAttribute('aria-valuemin', '0');
        track.setAttribute('aria-valuemax', '100');
        const fill = el('span');
        track.append(fill);
        const meta = el('div', undefined, 'download-video-meta');
        const message = el('span');
        const percentage = el('strong', undefined, 'download-video-percent');
        meta.append(message, percentage);
        const retry = el('button', '改用视频直链', 'media-retry');
        retry.type = 'button';
        entry.append(heading, track, meta, retry);
        return {entry, name, badge, track, fill, message, percentage, retry};
    }

    function transferSize(bytes) {
        if (bytes >= 1e9) return (bytes / 1e9).toFixed(2) + ' GB';
        if (bytes >= 1e6) return (bytes / 1e6).toFixed(1) + ' MB';
        return Math.round(bytes / 1e3) + ' KB';
    }

    function updateDownloadRow(row, video) {
        const labels = {
            queued:'排队中', preparing:'准备下载', downloading:'下载中', merging:'合并中',
            checking:'质检中', completed:'已完成', failed:'失败', stopped:'未完成', skipped:'已跳过',
        };
        const messages = {
            queued:'等待开始', preparing:'正在读取视频信息', downloading:'正在传输',
            merging:'正在合并音视频', checking:'正在检查音视频', completed:'已通过质检',
        };
        const label = labels[video.status] || labels.stopped;
        const stopped = video.status === 'failed' || video.status === 'stopped';
        const bytes = Number.isFinite(video.downloaded_bytes) ? transferSize(video.downloaded_bytes) : '';
        const total = video.total_bytes > 0 ? transferSize(video.total_bytes) : '';
        let message = video.message || messages[video.status] || '';
        if (video.status === 'downloading' && bytes) {
            message = total ? bytes + ' / ' + (video.estimated ? '约 ' : '') + total : '已下载 ' + bytes;
        } else if (video.status === 'completed' && bytes) {
            message += ' · ' + bytes;
        }
        const progress = video.status === 'queued' ? 0 : video.percent;
        const hasPercent = Number.isFinite(progress);
        const estimated = video.status === 'downloading' && video.estimated;
        const percentLabel = hasPercent ? (estimated ? '约 ' : '') + progress + '%' : '';
        row.entry.dataset.status = video.status;
        if (video.method) {
            const how = video.method === 'direct' ? '直连下载' : '浏览器会话';
            const size = video.width && video.height ? video.width + ' × ' + video.height + ' · ' : '';
            message = how + ' · ' + size + message;
        }
        row.name.textContent = (video.source ? platformName(video.source) + ' · ' : '') + video.title;
        row.badge.textContent = label;
        row.badge.dataset.tone = video.status === 'completed' ? 'success' : stopped ? 'error' : '';
        row.track.hidden = stopped || video.status === 'skipped';
        row.track.setAttribute('aria-label', video.title + ' 下载进度');
        row.track.setAttribute('aria-valuetext', percentLabel || message || label);
        if (hasPercent) row.track.setAttribute('aria-valuenow', progress);
        else row.track.removeAttribute('aria-valuenow');
        row.fill.style.width = hasPercent ? progress + '%' : '0%';
        row.message.textContent = message;
        row.percentage.textContent = percentLabel;
    }

    function updateDownloadPanel(panel, task) {
        const labels = {queued:'排队中', running:'进行中', completed:'已完成', partial:'部分完成', failed:'失败'};
        const videos = task.items || [];
        const completed = videos.filter(video => video.status === 'completed').length;
        const failed = videos.filter(video => video.status === 'failed').length;
        const stopped = videos.filter(video => video.status === 'stopped').length;
        const skipped = videos.filter(video => video.status === 'skipped').length;
        panel.name.textContent = task.keyword;
        const source = platforms[task.platform || 'youtube'].name;
        panel.counts.textContent = source + ' · ' + task.count + ' 项 · 已完成 ' + (videos.length ? completed : task.accepted || 0) + ' 项' +
            (failed ? ' · 失败 ' + failed + ' 项' : '') + (stopped ? ' · 未完成 ' + stopped + ' 项' : '') +
            (skipped ? ' · 跳过 ' + skipped + ' 项' : '');
        panel.badge.textContent = labels[task.status] || '处理中';
        panel.badge.dataset.tone = task.status === 'completed' ? 'success'
            : task.status === 'failed' ? 'error' : task.status === 'partial' ? 'warning' : '';
        for (const video of videos) {
            let row = panel.rows.get(video.id);
            if (!row) {
                row = makeDownloadRow();
                panel.rows.set(video.id, row);
                panel.videos.append(row.entry);
            }
            row.retry.hidden = !['greenvideo','bugpk'].includes(task.platform) || video.status !== 'failed';
            row.retry.onclick = () => useDirect(video);
            updateDownloadRow(row, video);
        }
        panel.footer.hidden = !task.message && !task.batch_token;
        panel.message.hidden = !task.message;
        panel.message.textContent = task.message || '';
        panel.link.hidden = !task.batch_token;
        if (task.batch_token) panel.link.href = '/?batch=' + task.batch_token + '#results';
    }

    function renderDownloads(tasks) {
        const version = JSON.stringify(tasks);
        if (taskVersion === version) return;
        taskVersion = version;
        const list = $('download-task-list');
        list.hidden = tasks.length === 0;
        $('download-tasks-empty').hidden = tasks.length > 0;
        const incoming = new Set(tasks.map(task => task.id));
        for (const [id, panel] of taskPanels) {
            if (incoming.has(id)) continue;
            panel.entry.remove();
            taskPanels.delete(id);
        }
        tasks.forEach((task, index) => {
            let panel = taskPanels.get(task.id);
            if (!panel) {
                panel = makeDownloadPanel();
                panel.details.open = index === 0;
                taskPanels.set(task.id, panel);
            }
            if (list.children[index] !== panel.entry) {
                list.insertBefore(panel.entry, list.children[index] || null);
            }
            updateDownloadPanel(panel, task);
        });
    }

    async function request(path, fields) {
        const options = {cache:'no-store'};
        if (fields) Object.assign(options, {
            method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(fields),
        });
        const response = await fetch((linkMode ? '/api/links' : '/api/searches') + path, options);
        const data = await response.json().catch(() => null);
        if (!response.ok || !data) throw new Error(data?.message || '无法连接工作台服务。');
        return data;
    }

    async function syncTasks() {
        if (polling || postingSearch || pane.hidden || document.hidden || $('manual-pane').hidden) return;
        const requested = search?.id || (linkMode && lastLinkId);
        const current = tabVersion;
        polling = true;
        try {
            const data = await request(requested ? '?search_id=' + encodeURIComponent(requested) : '');
            if (postingSearch || postingDownload || current !== tabVersion) return;
            available = new Set(data.available_platforms);
            if (linkMode) {
                providers = new Set(data.available_providers || []);
                for (const option of provider.options) option.disabled = !providers.has(option.value);
                if (!providers.has(provider.value) && providers.size && !linkEdited) {
                    provider.value = providers.values().next().value;
                    displayProvider();
                }
            }
            if (!linkMode && !requested && data.search && !formTouched && !form.elements.keyword.value) {
                for (const key of ['keyword', 'min_duration', 'min_height', 'max_results']) {
                    form.elements[key].value = data.search[key];
                }
                for (const input of platformInputs) input.checked = data.search.platforms.includes(input.value);
            }
            renderWarnings();
            const result = linkMode && (!requested || linkEdited) ? null : data.search;
            if (linkMode && result && !search) {
                provider.value = result.provider || 'native';
                displayProvider();
                linkForm.elements.force.checked = result.force;
                linkForm.elements.min_height.value = result.min_height;
            }
            renderSearch(result);
            renderDownloads(data.downloads);
        } catch (error) {
            if (current === tabVersion) renderStatus(error.message);
        } finally {
            polling = false;
        }
    }

    // Keep the multi-platform selection intact when switching modes.
    const auto = $('yt-auto'), autoForm = $('auto-form'), jobs = $('auto-jobs');
    const endpoint = '/api/auto';
    const autoPlatformInputs = Array.from(autoForm.querySelectorAll('input[name="platform"]'));
    const warningNodes = {youtube:$('yt-login-warning'), bilibili:$('bili-login-warning')};
    let platformWarnings = {};
    const checkedAutoPlatforms = () => autoPlatformInputs.filter(i=>i.checked && !i.disabled).map(i=>i.value);
    const taskPlatforms = t => t.platforms?.length ? t.platforms : ['youtube'];
    const sourceName = key => platforms[key || 'youtube'].name;
    function renderWarnings() {
        const chosen = auto.hidden ? platformInputs : autoPlatformInputs;
        for (const [key, node] of Object.entries(warningNodes)) {
            const text = platformWarnings[key] || '';
            const message = text && !text.includes(sourceName(key)) ? sourceName(key)+' · '+text : text;
            const relevant = auto.hidden && linkMode
                ? (key === 'youtube' ? /youtu\.?be/i : /bilibili/i).test(urls.value) ||
                    Boolean(search?.sources[key]?.candidates?.some(i=>i.action==='login_required'))
                : chosen.some(i=>i.checked && i.value===key);
            node.hidden = !text || !relevant || (auto.hidden && linkMode && (usesGreen() || usesBug() || usesWanyi() || usesDirect()));
            if (node.textContent !== message) node.textContent = message;
        }
    }
    function platformLabel(key, tag='span') {
        const label = el(tag, sourceName(key), 'auto-platform');
        label.dataset.platform = key || 'youtube';
        return label;
    }
    const states = {running:'运行中', pausing:'暂停中', paused:'已暂停', stopping:'终止中',
        completed:'已完成', cancelled:'已终止', exhausted:'未达目标'};
    const labels = {group:'待解析分 P', expanding:'解析分 P', duplicate:'本轮重复',
        queued:'待预检', probing:'预检中', ready:'等待下载', downloading:'下载中',
        accepted:'已完成', filtered:'不符合', history:'历史重复', retry:'自动重试', review:'待处理',
        skipped:'已放弃', unused:'未执行'};
    const fmt = n => Number(n || 0).toLocaleString('zh-CN');
    let currentJob = '', page = 1, autoBusy = false, syncing = false, version = 0;
    let activeAuto = false, loaded = false, prevList = '', priorRows = '', selectedTask;
    const modeKey = 'youtube_auto_mode';
    function manualSource(useLinks) {
        if (postingSearch || postingDownload || useLinks === linkMode) return;
        saved.set(linkMode, {job:search, selected:[...selected], message:submitStatus.textContent});
        tabVersion++;
        linkMode = useLinks;
        form.hidden = useLinks;
        linkForm.hidden = !useLinks;
        keywordTab.setAttribute('aria-pressed', String(!useLinks));
        linkTab.setAttribute('aria-pressed', String(useLinks));
        $('download-candidates-heading').textContent = useLinks ? '链接解析结果' : '候选视频';
        $('download-select-label').textContent = useLinks ? '全选可选项' : '全选可下载项';
        const old = saved.get(useLinks);
        search = old?.job || null;
        submitStatus.textContent = old?.message || '';
        selected.clear();
        for (const key of old?.selected || []) selected.add(key);
        searchVersion = '';
        renderSearch(search);
        renderWarnings();
        try { sessionStorage.setItem('manual_source', useLinks ? 'links' : 'keyword'); } catch {}
        syncTasks();
    }
    keywordTab.onclick = () => manualSource(false);
    linkTab.onclick = () => manualSource(true);
    const copyOriginal = $('media-copy');
    let originalShare = '';
    copyOriginal.onclick = async () => {
        try {
            await navigator.clipboard.writeText(originalShare);
            copyOriginal.textContent = '已复制原链接';
        } catch {
            submitStatus.textContent = '请手动复制原视频链接 ' + originalShare;
        }
    };
    function useDirect(video) {
        if (postingSearch || postingDownload) return;
        manualSource(true);
        if (active(search)) return;
        const fromBug = video ? video.provider === 'bugpk' : usesBug();
        provider.value = 'direct';
        mediaTitle.value = video?.title && !video.title.endsWith(video.id.slice(0,10)) ? video.title.slice(0,200) : '';
        provider.dispatchEvent(new Event('input', {bubbles:true}));
        directFromBug = fromBug;
        displayProvider();
        originalShare = video?.url || '';
        copyOriginal.hidden = !originalShare;
        copyOriginal.textContent = '复制原视频链接';
        urls.focus();
    }
    $('media-switch').onclick = () => {
        const items = search?.sources?.[provider.value]?.candidates || [];
        useDirect(items.length === 1 ? items[0] : null);
    };
    linkForm.addEventListener('input', event => {
        // Keep signed media URLs and Wanyi share parameters out of other providers.
        if (event.target === provider && (usesDirect() || ['direct', 'wanyi'].includes(linkForm.dataset.provider))) {
            directFromBug = usesDirect() && linkForm.dataset.provider === 'bugpk';
            urls.value = '';
            copyOriginal.hidden = true;
            originalShare = '';
            if (!usesDirect()) mediaTitle.value = '';
        }
        displayProvider();
        const count = urls.value.split(/\r?\n/).filter(s=>s.trim()).length;
        $('link-count').textContent = count ? count + ' 行 · 每行一条，最多 200 条' : '每行一条，最多 200 条';
        linkEdited = true;
        lastLinkId = '';
        try { sessionStorage.removeItem('manual_link_id'); } catch {}
        submitStatus.textContent = '';
        renderSearch(null);
        renderWarnings();
    });
    linkForm.addEventListener('submit', async event => {
        event.preventDefault();
        if (!linkMode || linkStart.disabled) return;
        const fields = {urls:urls.value, provider:provider.value, min_height:Number(linkForm.elements.min_height.value),
            force:linkForm.elements.force.checked, start:event.submitter === linkStart};
        if (usesDirect()) fields.title = mediaTitle.value.trim();
        tabVersion++;
        postingSearch = true;
        submitStatus.textContent = '';
        syncSelection();
        renderStatus('正在提交链接');
        try {
            const result = await request('', fields);
            if (usesDirect() || usesWanyi()) {
                urls.value = '';
                mediaTitle.value = '';
                $('link-count').textContent = '每行一条，最多 200 条';
            }
            linkEdited = false;
            lastLinkId = result.id;
            try { sessionStorage.setItem('manual_link_id', result.id); } catch {}
            renderSearch(result);
        } catch (error) {
            submitStatus.textContent = error.message;
            renderStatus(error.message);
        } finally {
            postingSearch = false;
            syncSelection();
            syncTasks();
        }
    });
    function switchMode(automatic) {
        auto.hidden = !automatic;
        $('manual-pane').hidden = automatic;
        $('auto-mode').setAttribute('aria-pressed', String(automatic));
        $('manual-mode').setAttribute('aria-pressed', String(!automatic));
        connection.hidden = automatic;
        $('auto-description').hidden = !automatic;
        renderWarnings();
        try { sessionStorage.setItem(modeKey, automatic?'1':'0'); } catch {}
        if (automatic) refreshAuto();
        else syncTasks();
    }
    $('manual-mode').onclick = () => switchMode(false);
    $('auto-mode').onclick = () => switchMode(true);
    function autoMessage(message) {
        $('auto-error').textContent = message || '';
        $('auto-error').hidden = !message;
    }
    function controls() {
        const state = selectedTask?.status;
        const hasSelection = checkedAutoPlatforms().length > 0;
        $('auto-start').disabled = autoBusy || activeAuto || !loaded || !hasSelection;
        const hint = $('auto-hint');
        const message = activeAuto ? '已有自动任务，可在下方管理'
            : !hasSelection ? '请至少选择一个可用平台' : '最多 10,000 条';
        if (hint.textContent !== message) hint.textContent = message;
        hint.toggleAttribute('data-alert', !hasSelection && !activeAuto);
        $('auto-pause').hidden = state !== 'running';
        $('auto-resume').hidden = state !== 'paused';
        $('auto-resume-channels').hidden = state !== 'running' || !Object.keys(selectedTask.blocked || {}).length;
        $('auto-stop').hidden = !['running','pausing','paused'].includes(state);
        for (const id of ['auto-pause','auto-resume','auto-resume-channels','auto-stop','auto-retry','auto-skip']) $(id).disabled = autoBusy;
    }
    for (const input of autoPlatformInputs) input.addEventListener('change', ()=>{controls();renderWarnings();});
    for (const input of platformInputs) input.addEventListener('change', renderWarnings);
    function metric(name, count, attention) {
        const box = el('div');
        box.append(el('span',name), el('strong',fmt(count),attention?'alert':''));
        if (attention) {
            const link = el('button','查看');
            link.type='button';
            link.onclick = () => { $('auto-filter').value='review'; changePage(1); };
            box.append(link);
        }
        return box;
    }
    const canRetry = t => ['running','paused','exhausted'].includes(t.status) && t.counts.review;
    function itemLink(item) {
        const source = platforms[item.platform || 'youtube'];
        if (item.url?.startsWith(source.watch)) return item.url;
        if (item.platform === 'bilibili') {
            const [bv, part] = item.vid.split('_p');
            return source.watch + encodeURIComponent(bv) + (part ? '?p=' + encodeURIComponent(part) : '');
        }
        return source.watch + encodeURIComponent(item.vid);
    }
    function renderItems(task) {
        const signature=JSON.stringify([task.id,task.items,task.status,task.page]);
        if (priorRows===signature) return;
        priorRows=signature;
        const rows=$('auto-rows');
        rows.replaceChildren();
        for (const item of task.items) {
            const tr=el('tr'), name=el('td'), tag=el('td');
            const a=el('a',item.title);
            a.href=itemLink(item);
            a.target='_blank'; a.rel='noopener noreferrer';
            name.append(a);
            const badge=el('span',labels[item.state]||item.state,'badge');
            badge.dataset.tone=({accepted:'success',retry:'warning',review:'error',filtered:'warning'})[item.state]||'';
            tag.append(badge);
            if (item.note && !['accepted','history'].includes(item.state)) tag.append(el('small',item.note));
            if (item.state==='review') {
                const line=el('div');
                for (const [action,title] of [['retry','重试'],['skip','放弃']]) {
                    if (action==='retry' && !canRetry(task)) continue;
                    const b=el('button',title); b.type='button';
                    b.onclick=()=>control(action,{video_id:item.vid});
                    line.append(b);
                }
                tag.append(line);
            }
            tr.append(name,platformLabel(item.platform,'td'),el('td',task.sources[item.idx].term),
                el('td',item.seconds?formatDuration(item.seconds):'—'),
                el('td',item.height?item.height+'p':'—'),tag);
            rows.append(tr);
        }
    }
    function renderChannels(task) {
        $('auto-channels').replaceChildren(...taskPlatforms(task).map(key=>{
            const sources=task.sources.filter(s=>(s.platform || 'youtube')===key);
            const done=sources.reduce((sum,s)=>sum+s.done,0);
            const found=sources.reduce((sum,s)=>sum+s.fetched,0);
            const line=el('div',undefined,'auto-channel');
            line.append(platformLabel(key),el('strong',fmt(done)+' 条合格'),el('small','已检索 '+fmt(found)+' 项'));
            if (task.blocked?.[key]) {
                const notice=el('small','已暂停 · '+task.blocked[key]);
                notice.dataset.alert='';
                line.append(notice);
            }
            return line;
        }));
    }
    function renderTask(data) {
        const task=data.task;
        selectedTask=task;
        platformWarnings=data.warnings || {youtube:data.warning};
        const enabled=data.available_platforms || ['youtube'];
        for (const input of autoPlatformInputs) {
            input.disabled=!enabled.includes(input.value);
            if (input.disabled) input.checked=false;
        }
        renderWarnings();
        activeAuto=data.jobs.some(t=>['running','paused','pausing','stopping'].includes(t.status));
        $('auto-dot').hidden=!activeAuto;
        $('auto-empty').hidden=!!task;
        $('auto-dashboard').hidden=!task;
        controls();
        if (!task) return;
        currentJob=task.id; page=task.page;
        const listSignature=JSON.stringify(data.jobs);
        if (prevList!==listSignature) {
            prevList=listSignature;
            jobs.replaceChildren(...data.jobs.map(t=>new Option(
                batchClock.format(new Date(t.created*1000))+' · '+taskPlatforms(t).map(sourceName).join(' + ')+
                ' · '+t.first_term+' · '+states[t.status],t.id)));
        }
        jobs.value=task.id;
        const c=task.counts, done=c.accepted||0, pct=done===task.target?100:Math.floor(done*1000/task.target)/10;
        const badge=$('auto-status');
        badge.textContent=states[task.status]||task.status;
        badge.dataset.tone=({completed:'success',paused:'warning',exhausted:'warning',running:'success'})[task.status]||'';
        $('auto-done').textContent=fmt(done);
        $('auto-goal').textContent=' / '+fmt(task.target)+' 条已通过质检';
        $('auto-policy').textContent=(task.min_duration?'至少 '+task.min_duration/60+' 分钟':'不限时长')+' · '+
            (task.min_height?task.min_height+'p':'不限画质')+' · '+new Set(task.sources.map(s=>s.term)).size+' 个关键词';
        $('auto-pct').textContent=pct+'%';
        $('auto-progress').setAttribute('aria-valuenow',pct);
        $('auto-progress').firstElementChild.style.width=pct+'%';
        $('auto-note').textContent=task.note;
        $('auto-note').hidden=!task.note;
        $('auto-note').toggleAttribute('data-ok',task.status==='completed');
        renderChannels(task);
        $('auto-metrics').replaceChildren(metric('已检索',task.raw),metric('本轮重复',task.repeats),
            metric('历史重复',c.history),metric('已预检',task.checked),metric('未达条件',c.filtered),
            metric('待处理',c.review,!!c.review));
        $('auto-review').hidden=!c.review;
        $('auto-review-count').textContent=fmt(c.review)+' 条多次失败，其他视频可继续采集';
        $('auto-retry').hidden=!canRetry(task);
        $('auto-results').hidden=!task.token;
        if (task.token) $('auto-results').href='/?batch='+task.token+'#results';
        $('auto-no-items').hidden=!!task.items.length;
        $('auto-no-items').textContent=task.status==='running'&&!task.raw?'正在检索候选视频':'当前筛选下没有视频';
        $('auto-page').textContent='共 '+fmt(task.total)+' 条 · 第 '+page+' / '+Math.max(1,Math.ceil(task.total/20))+' 页';
        $('auto-prev').disabled=page===1;
        $('auto-next').disabled=page*20>=task.total;
        renderItems(task);
        $('auto-sources').replaceChildren(...task.sources.map(s=>{
            const line=el('div',undefined,'auto-source');
            const name=el('span',s.term,'auto-term'),count=el('small',fmt(s.fetched)+' / '+fmt(s.done));
            if (s.state==='error') {count.textContent+=' · 异常';count.dataset.alert='';}
            if (s.state==='end') count.textContent+=' · 已搜完';
            line.append(platformLabel(s.platform),name,count); return line;
        }));
        $('auto-active').textContent=(c.expanding?c.expanding+' 解析 · ':'')+(c.probing||0)+' 预检 · '+(c.downloading||0)+' 下载';
        $('auto-idle').hidden=task.streams.length>0;
        $('auto-idle').textContent=task.status==='running' ? (c.retry?'等待自动重试':'正在补充候选视频') : states[task.status];
        $('auto-streams').replaceChildren(...task.streams.map(s=>{
            const row=makeDownloadRow();
            const transfer={status:'preparing',...s.progress,title:s.title};
            if (s.state==='probing') transfer.message='正在检查时长与可用画质';
            if (s.state==='expanding') transfer.message='正在读取分 P 标题与时长';
            if (transfer.percent>=100) transfer.percent=99;
            updateDownloadRow(row,transfer);
            row.name.prepend(platformLabel(s.platform),' · ');
            if (s.state==='probing' || s.state==='expanding') {
                row.badge.textContent=labels[s.state];
                row.track.hidden=true;
            }
            return row.entry;
        }));
    }
    async function autoRequest(suffix, fields) {
        const options={cache:'no-store'};
        if (fields) Object.assign(options,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(fields)});
        const response=await fetch(endpoint+suffix,options);
        const data=await response.json().catch(()=>null);
        if (!response.ok || !data) throw new Error(data?.message || '无法连接自动采集服务。');
        return data;
    }
    async function refreshAuto(force=false) {
        if (autoBusy || (!force && (syncing || pane.hidden || document.hidden))) return;
        if (!force && auto.hidden && loaded && !activeAuto && Object.values(warningNodes).every(node=>node.hidden)) return;
        const token=++version;
        syncing=true;
        const query=new URLSearchParams({page,filter:$('auto-filter').value});
        if (currentJob) query.set('job_id',currentJob);
        try {
            const data=await autoRequest('?'+query);
            if (token!==version) return;
            loaded=true;
            if ($('auto-error').dataset.network) {autoMessage('');delete $('auto-error').dataset.network;}
            renderTask(data);
        } catch(err) {
            if (token===version) {
                $('auto-error').dataset.network='1';autoMessage(err.message);
                loaded=false; controls();
            }
        } finally { if (token===version) syncing=false; }
    }
    function changePage(n) { page=n; refreshAuto(true); }
    jobs.onchange=()=>{ currentJob=jobs.value; $('auto-filter').value='all';changePage(1); };
    $('auto-filter').onchange=()=>changePage(1);
    $('auto-prev').onclick=()=>changePage(page-1);
    $('auto-next').onclick=()=>changePage(page+1);
    async function control(action, extra={}) {
        if (autoBusy) return;
        if (action==='stop' && !confirm('终止本轮自动采集？已通过质检的视频和历史记录会保留。')) return;
        if (action==='skip' && !extra.video_id && !confirm('放弃本轮所有待处理视频？')) return;
        autoBusy=true; ++version; syncing=false;
        controls();autoMessage('');
        try {
            const result=await autoRequest('',{action,job_id:currentJob,...extra});
            currentJob=result.id;
            if (action==='start') {page=1;$('auto-filter').value='all';}
        } catch(err) {autoMessage(err.message);}
        finally {autoBusy=false;controls();refreshAuto(true);}
    }
    autoForm.onsubmit=event=>{
        event.preventDefault();
        if ($('auto-start').disabled) return;
        const params=new FormData(autoForm);
        const keywords=String(params.get('keywords')).split(/[,，、;；\r\n]+/).map(s=>s.trim()).filter(Boolean);
        control('start',{keywords,platforms:checkedAutoPlatforms(),target:Number(params.get('target')),min_duration:Number(params.get('min_duration')),
            min_height:Number(params.get('min_height'))});
    };
    for (const a of ['pause','resume','stop','retry','skip']) $('auto-'+a).onclick=()=>control(a);
    $('auto-resume-channels').onclick=()=>control('resume_channels');
    if (location.protocol==='http:') {
        let restore=false;
        try {restore=sessionStorage.getItem(modeKey)==='1';} catch {}
        if (restore) switchMode(true);
        try { if (sessionStorage.getItem('manual_source')==='links') manualSource(true); } catch {}
        setInterval(refreshAuto,2000);
        window.addEventListener('hashchange',()=>refreshAuto());
        document.addEventListener('visibilitychange',()=>refreshAuto());
        refreshAuto();
    } else $('auto-mode').disabled=true;

    form.addEventListener('input', () => { formTouched = true; });
    for (const input of platformInputs) input.addEventListener('change', syncSelection);
    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (searchButton.disabled) return;
        tabVersion++;
        const values = new FormData(form);
        const fields = {
            keyword: values.get('keyword'),
            platforms: checkedPlatforms(),
            min_duration: Number(values.get('min_duration')),
            min_height: Number(values.get('min_height')),
            max_results: Number(values.get('max_results')),
        };
        postingSearch = true;
        submitStatus.textContent = '';
        syncSelection();
        renderStatus('正在提交检索');
        try {
            renderSearch(await request('', fields));
        } catch (error) {
            renderStatus(error.message);
            submitStatus.textContent = error.message;
        } finally {
            postingSearch = false;
            syncSelection();
            syncTasks();
        }
    });

    selectAll.addEventListener('change', () => {
        selected.clear();
        if (selectAll.checked) for (const key of checkboxes.keys()) selected.add(key);
        syncSelection();
    });

    downloadButton.addEventListener('click', async () => {
        if (downloadButton.disabled) return;
        tabVersion++;
        const submittedFor = search.id;
        const groups = {};
        for (const key of selected) {
            const [platform, id] = key.split(':');
            (groups[platform] ||= []).push(id);
        }
        postingDownload = true;
        submitStatus.textContent = '';
        syncSelection();
        try {
            const {results} = await request('/download', {search_id:submittedFor, candidate_ids:groups});
            const messages = [];
            for (const [platform, result] of Object.entries(results)) {
                const name = platforms[platform].name;
                if (result.id) {
                    if (search?.id === submittedFor) {
                        for (const id of groups[platform]) selected.delete(platform + ':' + id);
                    }
                    messages.push(name + ' 已提交 ' + result.count + ' 项');
                } else {
                    messages.push(name + ' · ' + result.message);
                }
            }
            submitStatus.textContent = messages.join('　|　');
        } catch (error) {
            submitStatus.textContent = error.message;
        } finally {
            postingDownload = false;
            syncSelection();
            syncTasks();
        }
    });

    if (location.protocol === 'http:') {
        setInterval(syncTasks, 2000);
        window.addEventListener('hashchange', syncTasks);
        document.addEventListener('visibilitychange', syncTasks);
        syncTasks();
    }
})();
