const assert = require('node:assert/strict');
const test = require('node:test');
const {discover} = require('./law_future.cjs');

const registry = [{source_key: 'law:000001', name: '시험법'}, {source_key: 'admrul:42', name: '시험 규칙'}];
const date = '20261230';
const list = {'법령ID': '000001', '법령명한글': '시험법', '법령일련번호': '12345', '시행일자': date,
    '공포일자': '20261201', '공포번호': '1'};
const law = {'법령': {'법령키': '0000012026123000001', '기본정보': {'법령ID': '000001', '법령명_한글': '시험법',
    '시행일자': date, '공포일자': '20261201', '공포번호': '1'}, '조문': {}}};

test('future detail uses the official serial and exact registered source', async () => {
    const found = await discover('2026-12-13', '2027-12-12', registry, async (method, args) => {
        if (method === 'lawSearch.do') {
            assert.equal(args.efYd, '20261213~20271212');
            return {LawSearch: {totalCnt: '1', law: list}};
        }
        assert.equal(args.MST, '12345');
        return law;
    });
    assert.deepEqual(found.candidates, [{raw_data: law}]);
    assert.deepEqual(found.query.unsupported, ['admrul', 'ordin']);
    assert.equal(found.query.official_results_read, 1);
    assert.ok(Number.isFinite(Date.parse(found.query.checked_at)));
});

test('an empty completed future search has a separate confirmation time', async () => {
    const result = await discover('2026-12-13', '2027-12-12', registry,
        async () => ({LawSearch: {totalCnt: 0}}));
    assert.equal(result.query.official_results_read, 0);
    assert.ok(Number.isFinite(Date.parse(result.query.checked_at)));
    assert.equal(result.coverage, 'NATIONAL_LAW_ONLY');
});

test('HTTP 200 with an API error, missing page or bad detail cannot report an empty verified list', async () => {
    for (const bad of [{error: 'invalid API key'}, {LawSearch: {totalCnt: 1}}]) {
        await assert.rejects(discover('2026-12-13', '2027-12-12', registry, async () => bad), /future source/i);
    }
    await assert.rejects(discover('2026-12-13', '2027-12-12', registry, async (method) => method === 'lawSearch.do'
        ? {LawSearch: {totalCnt: '1', law: list}} : {error: 'wrong body'}), /detail/);
});
