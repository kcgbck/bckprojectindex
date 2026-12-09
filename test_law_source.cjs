const { test } = require('node:test');
const assert = require('node:assert/strict');
const { registry, sourceFields, fetchCurrentSource } = require('./law_source.cjs');

const asOf = '2026-12-08T15:00:00Z'; // 한국 시간 12월 9일
const law = registry.find(item => item.source_key === 'law:011350');
const rule = registry.find(item => item.source_key === 'admrul:73104');
const ordinance = registry.find(item => item.source_key === 'ordin:2245363');

function lawResponse(overrides) {
    return { 법령: { 법령키: '0113502024122020597', 기본정보: {
        법령ID: '011350', 법령명_한글: law.name, 시행일자: '20261209', ...overrides,
    } } };
}

function ruleResponse(version, effectiveDate, current) {
    return { AdmRulService: { 행정규칙기본정보: {
        행정규칙ID: '73104', 행정규칙명: rule.name, 행정규칙일련번호: version,
        시행일자: effectiveDate, 현행여부: current,
    } } };
}

test('일반 법령의 선행 0과 기존 키를 보존하고 시행일을 한국 날짜로 확인한다', async () => {
    const result = await fetchCurrentSource(law, async () => ({ data: lawResponse() }), asOf);
    assert.deepEqual(result.fields, {
        id: 'law_1', source_key: 'law:011350', source_id: '011350',
        source_version: '0113502024122020597', effective_date: '2026-12-09', lastUpdated: '20261209',
    });
});

test('오류 JSON, 제목 누락, 다른 ID, 잘못된 날짜, 미래 시행 및 버전 누락을 거절한다', () => {
    for (const raw of [{}, { error: '오류' }, lawResponse({ 법령명_한글: '' }),
        lawResponse({ 법령ID: '999999' }), lawResponse({ 시행일자: '20260230' }),
        lawResponse({ 시행일자: '20261210' }), lawResponse({ 시행일자: '' })]) {
        assert.throws(() => sourceFields(law, raw, asOf));
    }
    const raw = lawResponse();
    delete raw.법령.법령키;
    assert.throws(() => sourceFields(law, raw, asOf));
});

test('행정규칙의 고정 버전과 현행 버전이 다르면 고유 ID로 확인한 원문과 기존 키를 연결한다', async () => {
    const oldVersion = '2100000225134';
    const newVersion = '2100000999999';
    const calls = [];
    const result = await fetchCurrentSource(rule, async item => {
        const params = new URL(item.api).searchParams;
        calls.push([params.get('ID'), params.get('LID')]);
        return { data: params.has('LID') ? ruleResponse(newVersion, '20261209', 'Y') :
            ruleResponse(oldVersion, '20230621', 'N') };
    }, asOf);
    assert.deepEqual(calls, [[oldVersion, null], [null, '73104']]);
    assert.equal(result.fields.id, oldVersion);
    assert.equal(result.fields.source_version, newVersion);
    assert.equal(result.fields.source_id, '73104');
    assert.equal(result.fields.effective_date, '2026-12-09');
    assert.equal(result.data.AdmRulService.행정규칙기본정보.현행여부, 'Y');
});

test('현행 확인 실패·조회 오류 시 고정 행정규칙을 대신 발행하지 않는다', async () => {
    const old = ruleResponse(rule.legacy_id, '20230621', 'N');
    await assert.rejects(fetchCurrentSource(rule, async () => ({ data: old }), asOf), /현행/);
    await assert.rejects(fetchCurrentSource(rule, async item => {
        if (new URL(item.api).searchParams.has('LID')) throw new Error('조회 실패');
        return { data: old };
    }, asOf), /조회 실패/);
});

test('조례는 고정 MST와 고유 ID 응답을 대조하며 기존 law_127로 조회된다', async () => {
    const calls = [];
    const result = await fetchCurrentSource(ordinance, async item => {
        const params = new URL(item.api).searchParams;
        calls.push([params.get('MST'), params.get('ID')]);
        return { data: { LawService: { 자치법규기본정보: {
            자치법규ID: '2245363', 자치법규명: ordinance.name,
            자치법규일련번호: '1959885', 시행일자: '20240726',
        } } } };
    }, asOf);
    assert.deepEqual(calls, [['1959885', null], [null, '2245363']]);
    assert.equal(result.fields.id, 'law_127');
    assert.equal(result.fields.source_key, 'ordin:2245363');
    assert.equal(result.fields.effective_date, '2024-07-26');
});

test('종전 고유 ID는 고정 원문 검증에, 후속 고유 ID는 현행 조회에 사용한다', async () => {
    const successor = registry.find(item => item.source_key === 'admrul:97304');
    const original = ruleResponse('2100000261918', '20250717', 'N');
    const current = ruleResponse('2100000279760', '20260522', 'Y');
    const originalInfo = original.AdmRulService.행정규칙기본정보;
    const currentInfo = current.AdmRulService.행정규칙기본정보;
    Object.assign(originalInfo, { 행정규칙ID: '71484', 행정규칙명: successor.name });
    Object.assign(currentInfo, { 행정규칙ID: '97304', 행정규칙명: successor.name });
    const requests = [];
    const result = await fetchCurrentSource(successor, async item => {
        const params = new URL(item.api).searchParams;
        requests.push([params.get('ID'), params.get('LID')]);
        return { data: params.has('ID') ? original : current };
    }, asOf);
    assert.deepEqual(requests, [['2100000261918', null], [null, '97304']]);
    assert.equal(result.fields.id, '2100000261918');
    assert.equal(result.fields.source_key, 'admrul:97304');
    assert.equal(result.fields.source_version, '2100000279760');
    assert.equal(result.data, current);

    await assert.rejects(fetchCurrentSource(successor, async () => ({ data: original }), asOf), /원천 ID/);
    currentInfo.현행여부 = 'N';
    await assert.rejects(fetchCurrentSource(successor, async item => ({
        data: new URL(item.api).searchParams.has('ID') ? original : current,
    }), asOf), /현행/);
});
