const registry = require('./config/law_registry.json');

const formatKstDay = new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Seoul' });

function normalizedTitle(title) {
    return typeof title === 'string' ? title.replace(/[()[\]{}\s·ㆍ]/g, '') : '';
}

// 고정 배치 검증 시 asOf는 원래 배치 시각이다. 현행 여부는 온라인 조회에서 별도로 검사한다.
function sourceFields(item, raw, asOf) {
    const target = new URL(item.api).searchParams.get('target');
    let info, sourceId, version, title, namespace;
    if (target === 'eflaw') {
        const law = raw?.법령 ?? raw?.Law;
        info = law?.기본정보;
        sourceId = info?.법령ID;
        version = law?.법령키;
        title = info?.법령명_한글;
        namespace = 'law';
    } else if (target === 'admrul') {
        info = raw?.AdmRulService?.행정규칙기본정보;
        sourceId = info?.행정규칙ID;
        version = info?.행정규칙일련번호;
        title = info?.행정규칙명;
        namespace = 'admrul';
    } else if (target === 'ordin') {
        const law = raw?.LawService ?? raw?.OrdinService;
        info = law?.자치법규기본정보 ?? law?.기본정보;
        sourceId = info?.자치법규ID;
        version = info?.자치법규일련번호;
        title = info?.자치법규명;
        namespace = 'ordin';
    } else {
        throw new Error('지원하지 않는 원천 유형: ' + target);
    }

    const sourceKey = namespace + ':' + sourceId;
    if (!/^\d+$/.test(sourceId) || sourceKey !== item.source_key ||
        !/^\d+$/.test(version) || !normalizedTitle(title) ||
        normalizedTitle(title) !== normalizedTitle(item.name)) {
        throw new Error(item.name + ': 원천 ID·버전·제목 불일치');
    }

    const date = String(info.시행일자 ?? '');
    if (!/^\d{8}$/.test(date)) throw new Error(item.name + ': 시행일 누락 또는 형식 오류');
    const isoDate = date.slice(0, 4) + '-' + date.slice(4, 6) + '-' + date.slice(6);
    const day = new Date(isoDate + 'T00:00:00Z');
    if (!Number.isFinite(day.getTime()) || day.toISOString().slice(0, 10) !== isoDate ||
        isoDate > formatKstDay.format(new Date(asOf))) {
        throw new Error(item.name + ': 유효하지 않거나 시행 예정인 날짜 ' + date);
    }
    return {
        id: item.legacy_id,
        source_key: sourceKey,
        source_id: String(sourceId),
        source_version: String(version),
        effective_date: isoDate,
        lastUpdated: date,
    };
}

// 기존 고정 일련번호로 받은 원문과 고유 ID 조회 결과를 대조하고 현행 응답을 선택한다.
async function fetchCurrentSource(item, fetchJson, asOf) {
    const url = new URL(item.api);
    const target = url.searchParams.get('target');
    const { data: pinned } = await fetchJson(item);
    // 후속 규정과 고유 ID가 다른 경우에도 고정 응답은 등록된 종전 ID로 대조한다.
    const pinnedSource = item.previous_source_key
        ? { ...item, source_key: item.previous_source_key }
        : item;
    const original = sourceFields(pinnedSource, pinned, asOf);
    if (target === 'eflaw') return { data: pinned, fields: original };

    const serialParam = target === 'admrul' ? 'ID' : 'MST';
    if (url.searchParams.get(serialParam) !== original.source_version) {
        throw new Error(item.name + ': 고정 일련번호와 응답 버전 불일치');
    }
    url.searchParams.delete(serialParam);
    const currentSourceId = item.source_key.split(':')[1];
    url.searchParams.set(target === 'admrul' ? 'LID' : 'ID', currentSourceId);
    const { data } = await fetchJson({ ...item, api: url.toString() });
    const fields = sourceFields(item, data, asOf);
    if (target === 'admrul' && data.AdmRulService.행정규칙기본정보.현행여부 !== 'Y') {
        throw new Error(item.name + ': 고유 ID 조회에서 현행 행정규칙 확인 실패');
    }
    if (original.source_version !== fields.source_version || original.effective_date !== fields.effective_date) {
        console.log('[원천 버전 확인]', item.name, original.source_version, '->', fields.source_version);
    }
    return { data, fields };
}

module.exports = { registry, sourceFields, fetchCurrentSource };
