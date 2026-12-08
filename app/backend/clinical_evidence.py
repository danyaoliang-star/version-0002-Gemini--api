"""Clinical review records for precise guideline passages and deterministic comparisons."""

import hashlib
from datetime import date, datetime, timezone
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Boolean, Column, Integer, String, Text, UniqueConstraint, select

from backend import clinical_applicability, health_trends
from backend.indicator_catalog import CATALOG, convert_measurement
from backend.knowledge import Base, KnowledgeChunk, KnowledgeDocument, active_chunks
from backend.medical_context import selected_report_values


class Scope(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    indicator: str
    min_age: int | None = Field(default=None, ge=0, le=120)
    max_age: int | None = Field(default=None, ge=0, le=120)
    sex: Literal['男', '女'] | None = None
    measurement_condition: str | None = Field(default=None, min_length=1, max_length=64)
    measurement_method: str | None = Field(default=None, min_length=1, max_length=100)
    procedure: Literal['fasting_glucose', 'ordinary_postmeal', 'ogtt_75g_2h'] | None = None
    clinical_use: Literal['diagnosis', 'screening'] | None = None
    pregnancy: Literal['nonpregnant', 'pregnant'] | None = None
    max_measurement_age_days: int | None = Field(default=None, ge=0)
    limits: str = Field(min_length=1, max_length=300)
    additional_prerequisites: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(default_factory=list, max_length=6)


class Boundary(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    operator: Literal['<', '<=', '>', '>=']
    value: float = Field(allow_inf_nan=False)
    unit: str = Field(max_length=30)


class ClinicalReviewInput(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    chunk_id: int = Field(gt=0)
    chunk_digest: str = Field(min_length=1, max_length=64)
    document_version: str = Field(min_length=1, max_length=64)
    source_key: str = Field(min_length=1, max_length=80)
    purpose: Literal['interpretation', 'followup', 'clinical_threshold', 'population_reference']
    reviewer: str = Field(min_length=1, max_length=100)
    review_note: str = Field(min_length=1, max_length=400)
    scope: Scope
    boundary: Boundary | None = None
    valid_from: date | None = None
    valid_through: date | None = None

    @model_validator(mode='after')
    def coherent(self):
        if self.scope.indicator not in CATALOG:
            raise ValueError('指标必须使用已有目录编码。')
        low, high = self.scope.min_age, self.scope.max_age
        if low is not None and high is not None and low > high:
            raise ValueError('适用年龄范围无效。')
        if self.valid_from and self.valid_through and self.valid_from > self.valid_through:
            raise ValueError('证据有效区间无效。')
        if self.scope.procedure and self.scope.indicator not in clinical_applicability.GLUCOSE_CODES:
            raise ValueError('葡萄糖检测方案只能绑定对应指标。')
        if self.boundary:
            if self.purpose not in ('clinical_threshold', 'population_reference'):
                raise ValueError('此证据用途不能发布数值界限。')
            if convert_measurement(self.scope.indicator, self.boundary.value,
                                   self.boundary.unit, CATALOG[self.scope.indicator]['unit']) is None:
                raise ValueError('界限单位无法与指标目录可靠换算。')
        elif self.purpose in ('clinical_threshold', 'population_reference'):
            raise ValueError('数值界限需要运算符、数值和单位。')
        return self


class ClinicalEvidenceReview(Base):
    __tablename__ = 'knowledge_clinical_reviews'
    __table_args__ = (UniqueConstraint('chunk_id', 'digest'),)
    id = Column(Integer, primary_key=True)
    # Preserve the review record after a source is reindexed or withdrawn.
    chunk_id = Column(Integer, nullable=False, index=True)
    digest = Column(String(64), nullable=False)
    reviewed_at = Column(String(40), nullable=False)
    detail = Column(Text, nullable=False)
    active = Column(Boolean, nullable=False, default=True)


def register(db, entry):
    row = db.execute(active_chunks().where(KnowledgeChunk.id == entry.chunk_id,
                                           KnowledgeChunk.retrievable.is_(True))).first()
    if row is None:
        raise ValueError('临床复核应对应已启用的证据片段。')
    chunk, document = row
    if (chunk.digest, document.version, document.source_key) != (entry.chunk_digest, entry.document_version, entry.source_key):
        raise ValueError('引文版本或摘要已变化，请重新核对。')
    if document.source_key == 'openbook-anatomy-physiology':
        raise ValueError('教材片段用于医学背景解释。请选择与该判断直接相关的临床来源。')
    detail = entry.model_dump_json()
    digest = hashlib.sha256(detail.encode('utf-8')).hexdigest()
    existing = db.scalar(select(ClinicalEvidenceReview).where(ClinicalEvidenceReview.chunk_id == chunk.id,
                                                              ClinicalEvidenceReview.digest == digest))
    if existing:
        if not existing.active:
            raise ValueError('该审核已撤回。重新专业审核后请提交新的审核内容。')
        return existing
    review = ClinicalEvidenceReview(chunk_id=chunk.id, digest=digest, detail=detail,
                                    reviewed_at=datetime.now(timezone.utc).isoformat())
    db.add(review)
    db.flush()
    return review


def active_reviews(db, ids=None, *, chunks=None):
    query = (select(ClinicalEvidenceReview, KnowledgeChunk, KnowledgeDocument)
             .join(KnowledgeChunk, ClinicalEvidenceReview.chunk_id == KnowledgeChunk.id)
             .join(KnowledgeDocument, KnowledgeChunk.document_id == KnowledgeDocument.id)
             .where(ClinicalEvidenceReview.active.is_(True), KnowledgeChunk.retrievable.is_(True),
                    KnowledgeChunk.enabled.is_(True), KnowledgeDocument.enabled.is_(True),
                    KnowledgeChunk.review_state.in_(('approved', 'source_verified')),
                    KnowledgeDocument.review_state.in_(('approved', 'source_verified'))))
    if ids is not None:
        query = query.where(ClinicalEvidenceReview.id.in_(ids))
    if chunks is not None:
        query = query.where(ClinicalEvidenceReview.chunk_id.in_(chunks))
    for record, chunk, document in db.execute(query.order_by(ClinicalEvidenceReview.id)):
        try:
            review = ClinicalReviewInput.model_validate_json(record.detail)
        except ValueError:
            continue
        today = datetime.now(health_trends.LOCAL_TIME).date()
        if (review.valid_from and review.valid_from > today) or (review.valid_through and review.valid_through < today):
            continue
        if (review.chunk_digest == chunk.digest and review.document_version == document.version
                and review.source_key == document.source_key
                and hashlib.sha256(record.detail.encode('utf-8')).hexdigest() == record.digest):
            yield record, review


def scopes_current(db, review_ids):
    return not review_ids or set(review_ids) == {record.id for record, _ in active_reviews(db, ids=review_ids)}


def scope_status(scope, profile, reading):
    age, sex = profile.get('年龄'), profile.get('性别')
    unknown = list(scope.additional_prerequisites)
    if scope.min_age is not None or scope.max_age is not None:
        if age is None:
            unknown.append('年龄')
        elif (scope.min_age is not None and age < scope.min_age
              or scope.max_age is not None and age > scope.max_age):
            return 'outside_scope', []
    if scope.sex:
        if not sex:
            unknown.append('性别')
        elif sex != scope.sex:
            return 'outside_scope', []
    if scope.measurement_condition:
        code = reading.get('code', scope.indicator)
        condition = health_trends.condition_key(code, reading.get('condition'))
        if not condition:
            unknown.append('检测条件')
        elif condition != health_trends.condition_key(code, scope.measurement_condition):
            return 'outside_scope', []
    if scope.measurement_method:
        method = health_trends.label(reading.get('method'))
        if not method:
            unknown.append('检测方法')
        elif method != health_trends.label(scope.measurement_method):
            return 'outside_scope', []
    if scope.procedure:
        procedure = clinical_applicability.protocol_label(reading)
        if not procedure:
            unknown.append('检测方案')
        elif procedure != scope.procedure:
            return 'outside_scope', []
    if scope.pregnancy:
        if profile.get('妊娠状态') not in ('nonpregnant', 'pregnant'):
            unknown.append('妊娠状态')
        elif profile['妊娠状态'] != scope.pregnancy:
            return 'outside_scope', []
    if scope.max_measurement_age_days is not None:
        stamp = health_trends.measurement_time(reading.get('date') or reading.get('measured_at'))
        if not stamp:
            unknown.append('检测日期')
        elif not 0 <= (datetime.now(health_trends.LOCAL_TIME).date() - stamp.date()).days <= scope.max_measurement_age_days:
            return 'outside_scope', []
    return ('conditional' if unknown else 'applicable'), unknown


def reviewed_comparisons(db, sources, findings, profiles):
    if not findings:
        return [], ()
    return reviewed_reading_comparisons(db, sources, (
        (reading, profile) for report, profile in zip(findings, profiles, strict=True)
        for reading in selected_report_values(report)
    ))


def reviewed_reading_comparisons(db, sources, readings_with_profiles):
    """Apply the same reviewed scope to each eligible reading and its own profile."""
    if not sources:
        return [], ()
    readings = list(readings_with_profiles)
    if not readings:
        return [], ()
    by_chunk = {identifier: source['id'] for source in sources
                for identifier in (source.get('table_chunk_ids') or [source['chunk_id']])}
    comparisons, ids = [], set()
    for record, review in active_reviews(db, chunks=by_chunk):
        for reading, profile in readings:
            if reading['code'] != review.scope.indicator:
                continue
            status, missing = scope_status(review.scope, profile, reading)
            if (review.purpose == 'clinical_threshold' and reading['code'] in clinical_applicability.GLUCOSE_CODES
                    and (not review.scope.procedure or not review.scope.clinical_use
                         or reading.get('status') not in ('confirmed', 'corrected'))):
                if status == 'applicable':
                    status = 'conditional'
                if status == 'conditional':
                    missing = [*missing, '已审核方案与已确认检测记录']
            comparison = {'id': f'clinical:{record.id}:{reading["id"]}', 'measurement': reading['id'],
                          'source': by_chunk[record.chunk_id], 'purpose': review.purpose,
                          'scope': status, 'conditions': review.scope.limits, 'missing': missing,
                          'indicator': review.scope.indicator, 'procedure': review.scope.procedure,
                          'clinical_use': review.scope.clinical_use,
                          'document_version': review.document_version}
            if review.boundary:
                limit = review.boundary
                comparison['boundary_spec'] = {'operator': limit.operator, 'boundary': limit.value, 'unit': limit.unit}
            if review.boundary and status == 'applicable':
                limit = review.boundary
                value = convert_measurement(reading['code'], reading['value'], reading['unit'], limit.unit)
                if value is not None:
                    matches = {'<': value < limit.value, '<=': value <= limit.value,
                               '>': value > limit.value, '>=': value >= limit.value}
                    comparison['comparison'] = {'operator': limit.operator, 'boundary': limit.value,
                                                'unit': limit.unit, 'met': matches[limit.operator]}
            comparisons.append(comparison)
            ids.add(record.id)
    return comparisons, tuple(sorted(ids))
