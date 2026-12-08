"""Publish and roll back immutable report Agent skills from a maintenance shell."""
import argparse
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import Column, ForeignKeyConstraint, Integer, String, Text, select
from sqlalchemy.orm import Session

from backend.knowledge import Base


SKILLS = {
    'compare-reports': '比较所选报告，标明可比性，按需查阅已审指南。',
    'prepare-followup': '整理复查准备清单，核对已记录安排、所选报告及缺项。',
    'review-week': '根据计划和打卡整理周回顾，标明证据与待确认的下周调整。',
}
MAX_SKILL_BYTES = 5000


class SkillRelease(Base):
    __tablename__ = 'agent_skill_release'
    name = Column(String(40), primary_key=True)
    version = Column(String(20), primary_key=True)
    body = Column(Text, nullable=False)
    digest = Column(String(64), nullable=False)


class SkillPublication(Base):
    __tablename__ = 'agent_skill_publication'
    __table_args__ = (ForeignKeyConstraint(['name', 'version'], ['agent_skill_release.name', 'agent_skill_release.version']),)
    id = Column(Integer, primary_key=True)
    name = Column(String(40), nullable=False, index=True)
    version = Column(String(20), nullable=False)
    actor = Column(String(100), nullable=False)
    action = Column(String(12), nullable=False)
    created_at = Column(String(40), nullable=False)


@dataclass(frozen=True)
class Skill:
    name: str
    version: str
    body: str
    digest: str

    def descriptor(self):
        return {'name': self.name, 'version': self.version, 'description': SKILLS[self.name]}


def make_skill(name, version, body):
    if name not in SKILLS or not re.fullmatch(r'v[1-9]\d{0,7}', version):
        raise ValueError('未知技能或无效版本。')
    data = body.encode('utf-8')
    if not data or len(data) > MAX_SKILL_BYTES or not body.startswith(f'---\nname: {name}\n'):
        raise ValueError('技能名称与 front matter 必须匹配，正文最多 5000 字节。')
    return Skill(name, version, body, hashlib.sha256(data).hexdigest())


def bundled_skill(name):
    path = Path(__file__).parent / 'agent_skills' / name / 'v1' / 'SKILL.md'
    return make_skill(name, 'v1', path.read_text(encoding='utf-8'))


def active_version(db, name):
    return db.scalar(select(SkillPublication.version).where(SkillPublication.name == name)
                     .order_by(SkillPublication.id.desc()).limit(1)) or 'v1'


def get_skill(db, name, version=None):
    if name not in SKILLS:
        raise ValueError('未知技能。')
    version = version or active_version(db, name)
    row = db.get(SkillRelease, (name, version))
    if row:
        skill = make_skill(row.name, row.version, row.body)
        if skill.digest != row.digest:
            raise ValueError('技能正文与已发布的哈希不匹配。')
        return skill
    if version == 'v1':
        return bundled_skill(name)
    raise ValueError('技能版本不存在。')


def seed_bundled_skills(db):
    for name in SKILLS:
        if db.get(SkillRelease, (name, 'v1')) is None:
            skill = bundled_skill(name)
            db.add(SkillRelease(name=name, version='v1', body=skill.body, digest=skill.digest))


def publish(db, name, version, actor, body=None):
    actor = actor.strip()
    if not actor or len(actor) > 100:
        raise ValueError('请提供发布人标识。')
    skill = make_skill(name, version, body) if body is not None else get_skill(db, name, version)
    if version == 'v1' and skill.digest != bundled_skill(name).digest:
        raise ValueError('随应用提供的 v1 正文固定，请发布新版本。')
    old = db.get(SkillRelease, (name, version))
    if old and old.digest != skill.digest:
        raise ValueError('该版本已经发布，请使用新版本。')
    if body is None and old is None and version != 'v1':
        raise ValueError('回滚目标必须是已发布的版本。')
    if not old:
        db.add(SkillRelease(name=name, version=version, body=skill.body, digest=skill.digest))
        db.flush()
    if active_version(db, name) != version:
        db.add(SkillPublication(name=name, version=version, actor=actor, created_at=datetime.now(UTC).isoformat(),
                                action='publish' if body is not None else 'rollback'))
    db.commit()
    return skill


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest='action', required=True)
    modes.add_parser('list')
    for action in ('publish', 'rollback'):
        command = modes.add_parser(action)
        command.add_argument('skill', choices=SKILLS)
        command.add_argument('version')
        command.add_argument('--actor', required=True)
        if action == 'publish':
            command.add_argument('source', type=Path)
    args = parser.parse_args()
    from backend.main import engine
    Base.metadata.create_all(engine, tables=[SkillRelease.__table__, SkillPublication.__table__])
    with Session(engine) as db:
        if args.action == 'list':
            print(json.dumps({name: active_version(db, name) for name in SKILLS}))
            return
        try:
            skill = publish(db, args.skill, args.version, args.actor,
                            args.source.read_text(encoding='utf-8') if args.action == 'publish' else None)
        except (OSError, ValueError) as exc:
            parser.exit(2, str(exc) + '\n')
        print(json.dumps({'name': skill.name, 'version': skill.version, 'sha256': skill.digest}))


