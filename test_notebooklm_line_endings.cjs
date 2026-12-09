'use strict';

const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const test = require('node:test');

test('LF 재수집과 CRLF 체크아웃에서 같은 통합본 경계를 사용한다', () => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'law-notebook-line-endings-'));
    const names = ['가법 시행령', '나법 시행령'];
    const body = JSON.stringify({ 조문: Array.from({ length: 97000 }, () => 'xxxxxxxxxxxxxxxxxxxxxxxxxx') }, null, 2);
    const threshold = 6.4 * 1024 * 1024;
    assert.ok(2 * Buffer.byteLength(body) + 1024 < threshold);
    assert.ok(2 * Buffer.byteLength(body.replace(/\n/g, '\r\n')) > threshold);

    const digests = [];
    try {
        for (const [label, input] of [['lf', body], ['crlf', body.replace(/\n/g, '\r\n')]]) {
            const folder = path.join(root, label);
            fs.mkdirSync(folder);
            fs.mkdirSync(path.join(folder, 'laws_txt'));
            fs.mkdirSync(path.join(folder, 'config'));
            fs.writeFileSync(path.join(folder, 'config', 'law_registry.json'),
                JSON.stringify(names.map((name, i) => ({ name, no: i + 1 }))));
            for (const name of names) {
                fs.writeFileSync(path.join(folder, 'laws_txt', name + '.txt'), input);
            }
            const program = path.join(folder, 'build_consolidated_txt.js');
            fs.copyFileSync(path.join(__dirname, 'build_consolidated_txt.js'), program);
            execFileSync(process.execPath, [program]);
            const out = path.join(folder, 'laws_consolidated');
            const files = fs.readdirSync(out).sort();
            assert.deepEqual(files, ['02_시행령_통합본_01.txt', '02_시행령_통합본_02.txt']);
            digests.push(files.map((file) => createHash('sha256')
                .update(fs.readFileSync(path.join(out, file))).digest('hex')));
        }
        assert.deepEqual(digests[0], digests[1]);
    } finally {
        const checked = path.relative(fs.realpathSync(os.tmpdir()), fs.realpathSync(root));
        if (checked && !checked.startsWith('..') && !path.isAbsolute(checked)) {
            fs.rmSync(root, { recursive: true, force: true });
        }
    }
});
