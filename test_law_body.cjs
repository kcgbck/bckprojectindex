const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs'); const os = require('os'); const path = require('path');
const {collect,validate} = require('./law_body.cjs');
const {registry,sourceFields} = require('./law_source.cjs');
test('LIVE off makes no request', async () => { let calls=0; await assert.rejects(collect('unused',{live:'off',fetch:()=>calls++})); assert.equal(calls,0); });
test('three failed requests leave no output and do not expose key', async () => { const dir=fs.mkdtempSync(path.join(os.tmpdir(),'body-')); let calls=0; await assert.rejects(collect(dir,{live:'on',key:'secret',fetch:async()=>{calls++; throw Error('secret')},sleep:async()=>{}}), e=>!e.message.includes('secret')); assert.equal(calls,3); assert.deepEqual(fs.readdirSync(dir),[]); });
test('178 entries succeed and a failed item leaves no output', async () => {
    const opts={live:'on',key:'test-key',clock:()=>new Date('2026-12-22T00:00:00Z'),sleep:async()=>{},source:async item=>{
        const [kind,id]=item.source_key.split(':'); let data;
        if (kind==='law') data={법령:{법령키:'12345',기본정보:{법령ID:id,법령명_한글:item.name,시행일자:'20200101'}, 조문:{조문단위:{조문여부:'조문',조문내용:'본문'}}, 부칙:[], 개정문:'', 제개정이유:''}};
        else if (kind==='admrul') data={AdmRulService:{행정규칙기본정보:{행정규칙ID:id,행정규칙일련번호:'12345',행정규칙명:item.name,시행일자:'20200101'}, 조문내용:['본문'], 부칙:[], 제개정이유:'', 첨부파일:[]}};
        else data={OrdinService:{자치법규기본정보:{자치법규ID:id,자치법규일련번호:'12345',자치법규명:item.name,시행일자:'20200101'}, 조문:{조:{조내용:'본문'}}, 부칙:[]}};
        return {data,fields:sourceFields(item,data,'2026-12-22T00:00:00Z')};
    }};
    const dir=fs.mkdtempSync(path.join(os.tmpdir(),'body-all-'));
    await collect(dir,opts); assert.equal(validate(dir),178);
    fs.writeFileSync(path.join(dir,'laws_txt','extra.txt'),'{}'); assert.throws(()=>validate(dir));
    const failed=fs.mkdtempSync(path.join(os.tmpdir(),'body-fail-')); let calls=0;
    await assert.rejects(collect(failed,{...opts,source:async (...args)=>{if (++calls===3) throw Error('failure'); return opts.source(...args);}}));
    assert.deepEqual(fs.readdirSync(failed),[]);
});

test('requires key before requests and sends diagnostic headers', async () => {
    let calls=0;
    await assert.rejects(collect('unused',{live:'on',key:'',fetch:async()=>calls++,sleep:async()=>{}}));
    assert.equal(calls,0);
    await assert.rejects(collect('unused',{live:'on',key:'secret',fetch:async (_url,opts)=>{
        calls++; assert.equal(opts.headers.Accept,'application/json, text/plain;q=0.9, */*;q=0.1');
        assert.equal(opts.headers['User-Agent'],'law-sync-diagnostic/1.0'); return {ok:false,status:503};
    },sleep:async()=>{}}), e=>e.message.includes('503') && !e.message.includes('secret'));
    assert.equal(calls,3);
});

test('body structure and request authorization are enforced', async () => {
    const {bodyStats} = require('./law_source.cjs');
    assert.throws(() => bodyStats(registry[0], {법령:{기본정보:{}}}));
    let calls = 0;
    await assert.rejects(collect('unused', {live:'on', key:'x', allow:async()=>false, fetch:async()=>{calls++;}, sleep:async()=>{}}), /수집 중지/);
    assert.equal(calls, 0);
});


test('seed body structure and incomplete sources', {skip:process.env.LAW_SYNC_SEED_TEST !== '1'}, async () => {
    const {bodyStats} = require('./law_source.cjs');
    const seed = JSON.parse(fs.readFileSync('.agent-state/law-sync/seed/body/laws_data.json', 'utf8'));
    for (const item of registry) {
        const row = seed.data.find(r => r.source_key === item.source_key);
        if (item.source_key.startsWith('law:')) {
            const reduced = {법령:{법령키:row.raw_data.법령.법령키, 기본정보:row.raw_data.법령.기본정보}};
            assert.throws(() => bodyStats(item, reduced));
        }
        if (item.source_key.startsWith('law:')) bodyStats(item, row.raw_data);
    }
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'body-seed-'));
    fs.mkdirSync(path.join(dir, 'laws_txt'));
    fs.writeFileSync(path.join(dir, 'laws_data.json'), JSON.stringify({...seed, data:seed.data.slice(0,1)}));
    assert.throws(() => validate(dir));
    const reduced = structuredClone(seed);
    for (const row of reduced.data.filter(r => r.source_key.startsWith('law:'))) {
        row.raw_data.법령 = {법령키:row.raw_data.법령.법령키, 기본정보:row.raw_data.법령.기본정보};
    }
    fs.writeFileSync(path.join(dir, 'laws_data.json'), JSON.stringify(reduced));
    assert.throws(() => validate(dir));
    await assert.rejects(collect(dir, {live:'on', key:'test', sleep:async()=>{}, source:async item=>{
        const row = reduced.data.find(r => r.source_key === item.source_key);
        return {data:row.raw_data, fields:row};
    }}));
    for (const item of registry) bodyStats(item, seed.data.find(r => r.source_key === item.source_key).raw_data);
    assert.equal(validate('.agent-state/law-sync/seed/body'), 178);
    assert.equal(Object.keys(validate('.agent-state/law-sync/seed/body', true)).length, 178);
    await assert.rejects(collect(dir, {live:'on', key:'test', sleep:async()=>{}, source:async item => ({data:{}, fields:{}})}),
        e => e.message.includes(registry[0].name) && e.message.includes('필수 구조 누락') && !e.message.includes('\n'));
});

test('CLI handshake accepts GO and rejects invalid input and EOF', async () => {
    const {Readable, Writable} = require('stream');
    const {cliAllow} = require('./law_body.cjs');
    for (const [input, expected] of [['NO\n', false], ['', false], ['GO\n', true]]) {
        let output='';
        const allow=cliAllow(Readable.from([input]), new Writable({write(chunk, _enc, done) {output+=chunk; done();}}));
        assert.equal(await allow(), expected);
        assert.equal(output, 'LAW_SYNC_NEXT\n');
    }
});
