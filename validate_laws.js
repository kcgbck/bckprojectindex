const fs = require('fs');
const path = require('path');

const { isDeepStrictEqual } = require('node:util');
const { registry: LAW_LIST, sourceFields } = require('./law_source.cjs');
const dataDir = process.argv[2] ? path.resolve(process.argv[2]) : __dirname;

console.log(`=== [법령 데이터 무결성 검증 시작] (총 ${LAW_LIST.length}개 대상) ===\n`);

// 정규화 헬퍼 (공백 및 특수문자 제거하여 비교)
function normalizeTitle(title) {
  if (!title) return '';
  return title.replace(/\s+/g, '').replace(/[\(\)\[\]\{\}\·\ㆍ]/g, '').trim();
}

function classifyLawType(name) {
  const norm = name.trim();
  if (norm.endsWith('조례') || norm.includes('조례')) return '자치법규';
  if (norm.endsWith('시행령') || norm.includes('시행령')) return '시행령';
  if (norm.endsWith('시행규칙') || norm.includes('시행규칙')) return '시행규칙';
  if (norm.endsWith('훈령') || norm.endsWith('예규') || norm.endsWith('고시') || norm.endsWith('공고') || norm.endsWith('지침')) return '행정규칙';
  if (norm.endsWith('법') || norm.endsWith('법률')) return '법률';
  return '기타규정';
}

let hasError = false;
const stats = {
  total: LAW_LIST.length,
  jsonMatched: 0,
  jsonMissing: 0,
  jsonMismatch: 0,
  txtMatched: 0,
  txtMissing: 0,
  txtMismatch: 0,
  categories: {}
};

// 1. LAW_LIST 중복 및 분류 검사
const nameSet = new Set();
for (const item of LAW_LIST) {
  if (nameSet.has(item.name)) {
    console.error(`[WARN] LAW_LIST에 중복된 법령명이 있습니다: ${item.name}`);
    hasError = true;
  }
  nameSet.add(item.name);
  const cat = classifyLawType(item.name);
  stats.categories[cat] = (stats.categories[cat] || 0) + 1;
}

// 2. laws_data.json 로드 및 인덱싱
const jsonPath = path.join(dataDir, 'laws_data.json');
const jsonMap = new Map();
const legacyMap = new Map();
let batchTime;

if (fs.existsSync(jsonPath)) {
  try {
    const rawJson = JSON.parse(fs.readFileSync(jsonPath, 'utf8'));
    batchTime = rawJson.metadata?.latestVersion;
    const entries = Array.isArray(rawJson.data) 
      ? rawJson.data 
      : (rawJson.data ? Object.values(rawJson.data) : Object.values(rawJson));

    for (const entry of entries) {
      if (entry && entry.title) {
        if (jsonMap.has(normalizeTitle(entry.title)) || legacyMap.has(entry.id)) {
          throw new Error('중복된 법령명 또는 기존 조회 키: ' + entry.title);
        }
        legacyMap.set(entry.id, entry);
        jsonMap.set(normalizeTitle(entry.title), entry);
      }
    }
    if (entries.length !== LAW_LIST.length) throw new Error('등록 목록과 배치 건수 불일치');
    console.log(`[OK] laws_data.json 로드 성공 (등록 법령 수: ${jsonMap.size})`);
  } catch (e) {
    console.error(`[FAIL] laws_data.json 파싱 실패: ${e.message}`);
    hasError = true;
  }
} else {
  console.error('[FAIL] laws_data.json 파일이 존재하지 않습니다.');
  hasError = true;
}

// 3. laws_txt 폴더 검증
const txtDir = path.join(dataDir, 'laws_txt');
if (!fs.existsSync(txtDir)) {
  console.error('[FAIL] laws_txt 폴더가 존재하지 않습니다.');
  hasError = true;
}

for (const item of LAW_LIST) {
  const normExpected = normalizeTitle(item.name);

  // JSON 대조
  const lawEntry = jsonMap.get(normExpected);
  if (!lawEntry) {
    console.error(`  ❌ [JSON 누락] '${item.name}' 엔트리가 laws_data.json에 없습니다.`);
    stats.jsonMissing++;
    hasError = true;
  } else {
    try {
      const fields = sourceFields(item, lawEntry.raw_data, batchTime);
      if (fields.source_key.startsWith('admrul:') &&
          lawEntry.raw_data.AdmRulService.행정규칙기본정보.현행여부 !== 'Y') {
        throw new Error('현행으로 확인되지 않은 행정규칙');
      }
      if (legacyMap.get(item.legacy_id) !== lawEntry || lawEntry.title !== item.name ||
          Object.entries(fields).some(([field, value]) => lawEntry[field] !== value)) {
        throw new Error('기존 조회 키 또는 원천 ID·버전·시행일 불일치');
      }
      stats.jsonMatched++;
    } catch (error) {
      console.error('  ❌ [JSON 불일치]', item.name, error.message);
      stats.jsonMismatch++;
      hasError = true;
    }
  }

  // TXT 파일 대조
  const txtPath = path.join(txtDir, `${item.name}.txt`);
  if (!fs.existsSync(txtPath)) {
    console.error(`  ❌ [TXT 누락] 파일 없음: laws_txt/${item.name}.txt`);
    stats.txtMissing++;
    hasError = true;
  } else {
    const statsInfo = fs.statSync(txtPath);
    if (statsInfo.size === 0) {
      console.error(`  ❌ [TXT 빈 파일] laws_txt/${item.name}.txt 크기가 0바이트입니다.`);
      stats.txtMismatch++;
      hasError = true;
    } else {
      try {
        const raw = JSON.parse(fs.readFileSync(txtPath, 'utf8'));
        if (!isDeepStrictEqual(raw, lawEntry?.raw_data)) throw new Error('통합 원문과 TXT 내용 불일치');
        stats.txtMatched++;
      } catch (error) {
        console.error('  ❌ [TXT 불일치]', item.name, error.message);
        stats.txtMismatch++;
        hasError = true;
      }
    }
  }
}

console.log('\n=== [검증 결과 통계] ===');
console.log(`- 대상 법령 수: ${stats.total}개`);
const catStr = Object.entries(stats.categories).map(([k, v]) => `${k} ${v}개`).join(', ');
console.log(`- 체계 분류: ${catStr}`);
console.log(`- laws_data.json 일치: ${stats.jsonMatched}/${stats.total} (누락: ${stats.jsonMissing}, 불일치: ${stats.jsonMismatch})`);
console.log(`- laws_txt/*.txt 일치: ${stats.txtMatched}/${stats.total} (누락: ${stats.txtMissing}, 불일치: ${stats.txtMismatch})`);

if (hasError) {
  console.log('\n❌ [검증 실패] 데이터 불일치 또는 누락이 발견되었습니다.');
  process.exit(1);
} else {
  console.log(`\n✅ [검증 통과] ${stats.total}개 모든 법령의 설정, JSON 데이터, 개별 TXT 파일이 100% 정상 일치합니다.`);
  process.exit(0);
}
