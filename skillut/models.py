# -*- coding: utf-8 -*-
"""SQLAlchemy 模型定义（PostgreSQL 持久层）。"""

from datetime import datetime, timezone

from flask_login import UserMixin
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.dialects.postgresql import JSONB

db = SQLAlchemy()
JSON_TYPE = db.JSON().with_variant(JSONB(), "postgresql")


def _now():
    return datetime.now(timezone.utc)


class User(UserMixin, db.Model):
    __tablename__ = "users"
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(64), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    is_admin = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=_now)


class Skill(db.Model):
    __tablename__ = "skills"
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(128), unique=True, nullable=False)
    name = db.Column(db.String(256))
    version = db.Column(db.String(32))
    class_ = db.Column("class", db.String(8))
    side_effect = db.Column(db.String(32))
    contract_json = db.Column(JSON_TYPE, nullable=False)
    package_path = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=_now)
    updated_at = db.Column(db.DateTime, default=_now, onupdate=_now)


class TestCase(db.Model):
    __tablename__ = "test_cases"
    id = db.Column(db.Integer, primary_key=True)
    skill_id = db.Column(db.Integer, db.ForeignKey("skills.id", ondelete="CASCADE"), nullable=False, index=True)
    case_key = db.Column(db.String(128), nullable=False)
    template = db.Column(db.String(16))
    name = db.Column(db.String(256))
    level = db.Column(db.String(8))
    sources_json = db.Column(JSON_TYPE)
    assertion = db.Column(db.Text)
    payload_json = db.Column(JSON_TYPE)
    scenario_json = db.Column(JSON_TYPE)
    expected_json = db.Column(JSON_TYPE)
    origin = db.Column(db.String(16), default="ai")
    created_at = db.Column(db.DateTime, default=_now)
    updated_at = db.Column(db.DateTime, default=_now, onupdate=_now)

    skill = db.relationship("Skill", backref="test_cases")


class Execution(db.Model):
    __tablename__ = "executions"
    id = db.Column(db.Integer, primary_key=True)
    skill_id = db.Column(db.Integer, db.ForeignKey("skills.id", ondelete="CASCADE"), nullable=False, index=True)
    status = db.Column(db.String(16), default="pending")
    mode = db.Column(db.String(16))
    allow_write = db.Column(db.Boolean, default=False)
    case_filter_json = db.Column(JSON_TYPE)
    checkpoint_json = db.Column(JSON_TYPE)
    started_at = db.Column(db.DateTime)
    finished_at = db.Column(db.DateTime)
    results_json = db.Column(JSON_TYPE)
    report_html = db.Column(db.Text)
    metrics_json = db.Column(JSON_TYPE)
    gates_json = db.Column(JSON_TYPE)
    token_total = db.Column(db.Integer)
    duration_total = db.Column(db.Float)
    error = db.Column(db.Text)

    skill = db.relationship("Skill", backref="executions")


class ExecutionLog(db.Model):
    __tablename__ = "execution_logs"
    exec_id = db.Column(db.Integer, primary_key=True)
    seq = db.Column(db.Integer, primary_key=True)
    line = db.Column(db.Text)


class Setting(db.Model):
    __tablename__ = "settings"
    key = db.Column(db.String(64), primary_key=True)
    value = db.Column(db.Text)