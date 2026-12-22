const fs = require('fs');
const path = require('path');
const { registry, sourceFields, bodyStats, fetchCurrentSource } = require('./law_source.cjs');
const safeName = name => name.replace(/[\\/:*?"<>|]/g, '') + '.txt';
function category(title, raw) {
    if (raw?.AdmRulService?.행정규칙기본정보?.행정규칙종류) return `행정규칙(${raw.AdmRulService.행정규칙기본정보.행정규칙종류})`;
    if (raw?.AdmRulService) return '행정규칙';
    if (raw?.OrdinService || raw?.ordin || raw?.자치법규 || title.includes('조례')) return '자치법규(조례)';
    if (title.endsWith('시행규칙')) return '시행규칙';
    if (title.endsWith('시행령')) return '시행령';
    if (title.endsWith('법') || title.endsWith('법률')) return '법률';
    if (['고시','공고','훈령','예규'].some(s => title.endsWith(s))) return '행정규칙';
    return '기타규정';
}
async function collect(dir, options = {}) {
    if ((options.live ?? process.env.LAW_SYNC_LIVE) !== 'on') throw Error('수집 비활성화');
    const key = options.key ?? process.env.LAW_API_KEY ?? '';
    if (!key.trim()) throw Error('API 키 누락');
    const fetcher = options.fetch || fetch, sleep = options.sleep || (ms => new Promise(r => setTimeout(r, ms)));
    const now = options.clock || (() => new Date());
    const started = now().toISOString();
    async function fetchJson(item) {
        const url = new URL(item.api); url.searchParams.set('OC', key);
        for (let i = 0; i < 3; i++) {
            if (options.allow && !(await options.allow())) throw Object.assign(Error('수집 중지: 기존 작업 확인 실패'), {safeFailure:true});
            try {
                const res = await fetcher(url.toString(), {method:'GET', redirect:'manual', signal:AbortSignal.timeout(15000), headers:{Accept:'application/json, text/plain;q=0.9, */*;q=0.1','User-Agent':'law-sync-diagnostic/1.0'}});
                if (!res.ok) throw Object.assign(Error('HTTP'), {safeReason:'HTTP ' + Number(res.status)});
                try { return {data: JSON.parse(await res.text())}; }
                catch (_) { throw Object.assign(Error('JSON'), {safeReason:'JSON 오류'}); }
            } catch (e) {
                const code = e?.cause?.code || e?.code;
                const reason = e.safeReason || (e.name === 'TimeoutError' || e.name === 'AbortError' ? '시간 초과' : '연결 오류' + (/^[A-Z0-9_]+$/.test(code || '') ? ' ' + code : ''));
                if (i === 2) throw Object.assign(Error(item.name + ': ' + reason), {safeFailure:true});
                await sleep(2000);
            }
        }
    }
    const data = [];
    for (let i = 0; i < registry.length; i++) {
        const item = registry[i];
        let result;
        try { result = await (options.source || fetchCurrentSource)(item, fetchJson, started); }
        catch (e) { throw Error(e.safeFailure ? e.message : item.name + ': 검증 실패'); }
        bodyStats(item, result.data);
        data.push({...result.fields, title:item.name, category:category(item.name, result.data), raw_data:result.data});
        if (i + 1 < registry.length) await sleep((i + 1) % 5 === 0 ? 7000 : 300);
    }
    const n = data.length;
    const doc = {metadata:{latestVersion:now().toISOString(), attemptedCount:n, successCount:n, failCount:0, successRate:100, abortedEarly:false, abortReason:null, fetchedCount:n, retainedPreviousCount:0, totalDataCount:n}, data};
    fs.mkdirSync(path.join(dir, 'laws_txt'), {recursive:true});
    for (const row of data) fs.writeFileSync(path.join(dir, 'laws_txt', safeName(row.title)), JSON.stringify(row.raw_data, null, 2));
    fs.writeFileSync(path.join(dir, 'laws_data.json'), JSON.stringify(doc, null, 2));
    return doc;
}
function validate(dir, inspectMode = false) {
    const doc = JSON.parse(fs.readFileSync(path.join(dir, 'laws_data.json'), 'utf8'));
    if (!Array.isArray(doc.data) || doc.data.length !== registry.length) throw Error('법령 개수 불일치');
    const rows = new Map(doc.data.map(r => [r.source_key,r]));
    if (rows.size !== registry.length) throw Error('법령 중복');
    const names = new Set();
    const stats = {};
    for (const item of registry) {
        const row = rows.get(item.source_key); if (!row || row.title !== item.name) throw Error('등록 목록 불일치');
        const fields = sourceFields(item, row.raw_data, doc.metadata.latestVersion);
        stats[item.source_key] = {title:item.name, version:fields.source_version, date:fields.effective_date, ...bodyStats(item, row.raw_data)};
        for (const [k,v] of Object.entries(fields)) if (row[k] !== v) throw Error('필드 불일치: ' + k);
        const name = safeName(item.name); if (names.has(name)) throw Error('파일명 중복'); names.add(name);
        const txt = JSON.parse(fs.readFileSync(path.join(dir, 'laws_txt', name), 'utf8'));
        if (JSON.stringify(txt) !== JSON.stringify(row.raw_data)) throw Error('원문 불일치');
    }
    const files = fs.readdirSync(path.join(dir, 'laws_txt'));
    if (files.length !== names.size || files.some(f => !names.has(f))) throw Error('여분 TXT');
    return inspectMode ? stats : rows.size;
}
function cliAllow(input, output) {
    const readline = require('readline').createInterface({input, crlfDelay:Infinity});
    const lines = readline[Symbol.asyncIterator]();
    const allow = async () => {
        output.write('LAW_SYNC_NEXT\n');
        const line = await lines.next();
        return !line.done && line.value === 'GO';
    };
    allow.close = () => { readline.close(); input.pause(); };
    return allow;
}
module.exports = {collect, validate, category, safeName, cliAllow};
if (require.main === module) {
    (async () => { const [cmd, dir] = process.argv.slice(2); if (!dir) throw Error('경로 필요');
        if (cmd === 'collect') {
            const allow = cliAllow(process.stdin, process.stdout);
            try { await collect(dir, {allow}); } finally { allow.close(); }
        } else if (cmd === 'inspect') console.log(JSON.stringify(validate(dir, true))); else if (cmd === 'validate') console.log(`검증 성공: ${validate(dir)}개`); else throw Error('명령 오류');
    })().catch(e => { console.error('본문 처리 실패: ' + e.message); process.exitCode = 1; });
}
