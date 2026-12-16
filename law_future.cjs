"use strict";

const fs = require('node:fs');
const {registry} = require('./law_source.cjs');

const formatKstDay = new Intl.DateTimeFormat('sv-SE', {timeZone: 'Asia/Seoul'});
const RELEASE_LOOKAHEAD_DAYS = 365;
const PAGE_SIZE = 100;
const PAGE_LIMIT = 25;
const REQUEST_LIMIT = 24 * 1024 * 1024;

function rawDate(value) {
    if (!/^\d{8}$/.test(String(value))) throw new Error('Invalid date in official response');
    const raw = String(value);
    const iso = `${raw.slice(0, 4)}-${raw.slice(4, 6)}-${raw.slice(6)}`;
    const instant = new Date(iso + 'T00:00:00Z');
    if (!Number.isFinite(instant.valueOf()) || instant.toISOString().slice(0, 10) !== iso) {
        throw new Error('Invalid date in official response');
    }
    return iso;
}

function addDays(iso, days) {
    const time = new Date(iso + 'T00:00:00Z');
    time.setUTCDate(time.getUTCDate() + days);
    return time.toISOString().slice(0, 10);
}

function normalizeTitle(value) {
    return String(value || '').replace(/[()[\]{}\s·ㆍ]/g, '');
}

async function discover(from, until, registered, readJson) {
    const allowed = new Map(registered.filter(row => row.source_key.startsWith('law:'))
        .map(row => [row.source_key, row.name]));
    const candidates = new Map();
    const query = {from, until, target: 'eflaw', nw: 2, source_types: ['law'], unsupported: ['admrul', 'ordin']};
    const id = value => /^\d+$/.test(String(value));
    const day = value => value.replaceAll('-', '');
    let total, read = 0;
    for (let page = 1; page <= PAGE_LIMIT; page += 1) {
        const answer = await readJson('lawSearch.do', {target: query.target, nw: query.nw,
            efYd: `${day(from)}~${day(until)}`, display: PAGE_SIZE, page, sort: 'efasc'});
        const found = answer?.LawSearch;
        const count = Number(found?.totalCnt);
        if (found?.totalCnt == null || !Number.isInteger(count) || count < 0 ||
            (total !== undefined && total !== count) || count > PAGE_SIZE * PAGE_LIMIT) {
            throw new Error('Future source list is incomplete or invalid');
        }
        total = count;
        const laws = Array.isArray(found.law) ? found.law : found.law ? [found.law] : [];
        if (laws.length !== Math.min(PAGE_SIZE, total - read)) throw new Error('Incomplete future source page');
        for (const law of laws) {
            const source = 'law:' + law.법령ID;
            if (!allowed.has(source)) continue;
            const mst = String(law.법령일련번호);
            const effective = rawDate(law.시행일자);
            if (effective < from || effective > until || !id(mst) ||
                normalizeTitle(allowed.get(source)) !== normalizeTitle(law.법령명한글)) {
                throw new Error('Invalid registered future source reference');
            }
            const identity = `${mst}:${effective}`;
            if (candidates.has(identity)) throw new Error('Duplicate official future source');
            candidates.set(identity, law);
        }
        read += laws.length;
        if (read === total) break;
    }
    const confirmed = [];
    for (const item of candidates.values()) {
        const mst = String(item.법령일련번호);
        const raw = await readJson('lawService.do', {target: query.target, MST: mst, efYd: String(item.시행일자)});
        const body = raw?.법령 ?? raw?.Law;
        const info = body?.기본정보;
        if (String(info?.법령ID) !== String(item.법령ID) || !id(body?.법령키) ||
            normalizeTitle(info?.법령명_한글) !== normalizeTitle(item.법령명한글) ||
            String(info?.공포일자) !== String(item.공포일자) ||
            String(info?.공포번호) !== String(item.공포번호) ||
            rawDate(info?.시행일자) !== rawDate(item.시행일자) || (!body.조문 && !body.부칙 && !body.별표)) {
            throw new Error('Future detail does not match the official list');
        }
        confirmed.push({raw_data: raw});
    }
    return {coverage: 'NATIONAL_LAW_ONLY', query: {...query, official_results_read: read,
        result: read ? 'COMPLETE' : 'EMPTY_UNCONFIRMED', checked_at: new Date().toISOString()}, candidates: confirmed};
}

async function readOfficial(endpoint, params) {
    const url = new URL(endpoint, 'https://www.law.go.kr/DRF/');
    url.search = new URLSearchParams({OC: process.env.LAW_API_KEY, type: 'JSON', ...params}).toString();
    const response = await fetch(url, {redirect: 'error', signal: AbortSignal.timeout(20000)});
    if (!response.ok) throw new Error('Official API rejected request');
    const buffers = [];
    let bytes = 0;
    for await (const part of response.body) {
        bytes += part.length;
        if (bytes > REQUEST_LIMIT) throw new Error('Official response exceeded size limit');
        buffers.push(part);
    }
    return JSON.parse(Buffer.concat(buffers).toString('utf-8'));
}

async function run(batchInput, resultOutput) {
    const clock = JSON.parse(fs.readFileSync(batchInput, 'utf8')).metadata.latestVersion;
    const today = formatKstDay.format(new Date(clock));
    let result;
    try {
        if (!process.env.LAW_API_KEY) throw new Error('Missing official API secret');
        result = await discover(addDays(today, 1), addDays(today, RELEASE_LOOKAHEAD_DAYS), registry, readOfficial);
        result.candidates.forEach(row => { row.observed_on = today; });
    } catch {
        result = {coverage: 'LOOKUP_FAILED', candidates: []};
    }
    fs.writeFileSync(resultOutput, JSON.stringify(result) + '\n', {encoding: 'utf8', flag: 'wx'});
    console.log(`Future source lookup: ${result.coverage} (${result.candidates.length} confirmed candidates)`);
}

module.exports = {discover, rawDate};
if (require.main === module) {
    run(process.argv[2], process.argv[3]).catch(() => { process.exitCode = 1; });
}
