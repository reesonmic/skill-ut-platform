# 部署方案：ECS + PostgreSQL + 多用户

> 版本：v0.1（草案，待评审）
> 日期：2026-12-25
> 范围：把单机 SQLite 的 Skill UT 平台改造为多用户共同使用的 Web 平台，部署到阿里云 ECS，使用 PostgreSQL 数据库，Docker 容器化交付。
> 状态：方案先行，确认后再改实现。

---

## 1. 决策记录（2026-12-25 已确认）

| 事项 | 结论 |
|---|---|
| 用户模型 | **全员共享，不区分用户**——所有用户能看到同套 skill/用例/执行记录 |
| 认证 | **平台自带登录**——用户名 + 密码，werkzeug 哈希，Session/Cookie |
| 部署 | **Docker 容器化**——Dockerfile + docker-compose（app + PG + nginx） |
| 数据 | **从零开始**——全新 PG 空库，不迁移旧 SQLite 数据 |

---

## 2. 现状 → 目标

| 维度 | 当前（单机 SQLite） | 目标（ECS + PG 多用户） |
|---|---|---|
| 数据库 | SQLite 单文件（`~/.skillut/data/skillut.db`），线程锁串行写 | PostgreSQL，连接池并发读写，多用户同时在线无锁竞争 |
| 认证 | 无（本地单用户，无登录） | 平台自带登录（username/password），登录后访问全部功能 |
| 后端 | Flask `app.run()` 单进程，debug=False | Gunicorn 多 worker + Nginx 反向代理 |
| 部署 | 桌面手工双击/命令行 `py -m skillut serve` | Docker Compose 一键启动（`docker compose up -d`） |
| 静态资源 | Flask 直出（模板渲染） | Nginx serve 静态，动态请求 proxy 到 Gunicorn |
| 配置 | 环境变量 + `settings` 表 | 环境变量优先（`DATABASE_URL`、`SECRET_KEY` 等），数据库兜底 |
| Git 存储 | 可选启用（`~/.skillut/repo` 本地工作树） | 启用，token/仓库地址通过环境变量或配置页注入 |

---

## 3. 架构图

```
┌──────────────────────────────────────────────────────┐
│                    ECS (Docker Host)                  │
│                                                       │
│  ┌──────────┐   ┌──────────────┐   ┌──────────────┐  │
│  │  Nginx   │   │ Flask App    │   │  PostgreSQL  │  │
│  │  :80     │──▶│ (Gunicorn)   │──▶│  :5432       │  │
│  │          │   │ :8000 × 4    │   │              │  │
│  └──────────┘   └──────────────┘   └──────────────┘  │
│                                                       │
│  静态文件     /static/* 直接 nginx serve               │
│  动态请求     / → /api/* → gunicorn → flask            │
│  产物仓库     GitHub (网络，每机一个 token)              │
└──────────────────────────────────────────────────────┘
```

- **Nginx**：反向代理 + 静态文件服务 + 请求日志
- **Gunicorn**：4 个 worker 进程，处理并发请求
- **PostgreSQL**：数据持久层，连接池管理
- **产物仓库**：代码仓库外的独立 Git 仓库，存储 skill/用例/报告的版本化快照（延续现有 `gitstore.py` 的模型，多用户共享同一个仓库）

---

## 4. 数据库改造（SQLite → PostgreSQL）

### 4.1 技术选型

| 方案 | 评估 |
|---|---|
| 原生 psycopg2 + 手写 SQL | 与当前 `store.py` 风格一致，改动量小，但无连接池、无 ORM 类型安全 |
| **SQLAlchemy + Flask-SQLAlchemy（推荐）** | 连接池内置、声明式模型、迁移工具（Alembic）、Flask 生态集成好 |
| Peewee | 轻量 ORM，但生态不如 SQLAlchemy |

**选择 SQLAlchemy + Flask-SQLAlchemy**。理由：
- Gunicorn 多 worker 需要连接池（psycopg2 自带连接池或 SQLAlchemy 管理）
- 后续扩展（用户表、权限）时模型层明显更干净
- Alembic 支持增量迁移，升级不丢数据
- 当前 `store.py` 约 300 行，用 ORM 重构后可缩减到 150 行

### 4.2 表结构（不变，迁移到 PG）

现有 5 张表保持不变，迁移到 PostgreSQL：

```sql
CREATE TABLE users (
    id SERIAL PRIMARY KEY,
    username VARCHAR(64) UNIQUE NOT NULL,
    password_hash VARCHAR(256) NOT NULL,  -- werkzeug generate_password_hash
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE TABLE skills (
    id SERIAL PRIMARY KEY,
    code VARCHAR(128) UNIQUE NOT NULL,
    name VARCHAR(256),
    version VARCHAR(32),
    class VARCHAR(8),
    side_effect VARCHAR(32),
    contract_json JSONB NOT NULL,
    package_path TEXT,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);

CREATE TABLE test_cases (
    id SERIAL PRIMARY KEY,
    skill_id INTEGER REFERENCES skills(id) ON DELETE CASCADE,
    case_key VARCHAR(128) NOT NULL,
    template VARCHAR(16),
    name VARCHAR(256),
    level VARCHAR(8),
    sources_json JSONB,
    assertion TEXT,
    payload_json JSONB,
    scenario_json JSONB,
    expected_json JSONB,
    origin VARCHAR(16) DEFAULT 'ai',
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);
CREATE INDEX idx_cases_skill ON test_cases(skill_id);

CREATE TABLE executions (
    id SERIAL PRIMARY KEY,
    skill_id INTEGER REFERENCES skills(id) ON DELETE CASCADE,
    status VARCHAR(16) DEFAULT 'pending',
    mode VARCHAR(16),
    allow_write BOOLEAN DEFAULT FALSE,
    case_filter_json JSONB,
    started_at TIMESTAMP,
    finished_at TIMESTAMP,
    results_json JSONB,
    report_html TEXT,
    metrics_json JSONB,
    gates_json JSONB,
    token_total INTEGER,
    duration_total DOUBLE PRECISION,
    error TEXT
);
CREATE INDEX idx_exec_skill ON executions(skill_id);

CREATE TABLE execution_logs (
    exec_id INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    line TEXT,
    PRIMARY KEY(exec_id, seq)
);

CREATE TABLE settings (
    key VARCHAR(64) PRIMARY KEY,
    value TEXT
);
```

**关键差异**：
- `SQLite INTEGER PRIMARY KEY AUTOINCREMENT` → `PostgreSQL SERIAL`
- `SQLite TEXT` for JSON → `PostgreSQL JSONB`（支持索引、查询 JSON 字段）
- 新增 `users` 表（登录认证）

### 4.3 SQLAlchemy 模型示例

```python
# skillut/models.py
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.dialects.postgresql import JSONB

db = SQLAlchemy()

class Skill(db.Model):
    __tablename__ = 'skills'
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(128), unique=True, nullable=False)
    name = db.Column(db.String(256))
    contract_json = db.Column(JSONB, nullable=False)
    # ...

class User(db.Model):
    __tablename__ = 'users'
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(64), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
```

### 4.4 迁移策略

- 开发环境：使用 `docker-compose` 启动本地 PG，连接 `postgresql://skillut:skillut@localhost:5432/skillut`
- 生产环境：ECS 上的 PG 容器或阿里云 RDS，连接串通过环境变量 `DATABASE_URL` 注入
- 迁移工具：Alembic（`flask db init` / `flask db migrate` / `flask db upgrade`）
- **从零开始**——首次启动自动建表（`db.create_all()`），不迁移旧 SQLite 数据

---

## 5. 认证系统

### 5.1 技术栈

| 组件 | 选型 |
|---|---|
| 登录管理 | Flask-Login（Session/Cookie） |
| 密码哈希 | werkzeug `generate_password_hash` / `check_password_hash` |
| 用户注册 | 开放注册 或 管理员创建（待确认） |

### 5.2 路由

```python
GET  /login          # 登录页
POST /login          # 提交登录
GET  /register       # 注册页（如开放注册）
POST /register       # 提交注册
GET  /logout         # 退出
```

### 5.3 未登录行为

所有功能页面（`/skills` `/cases` `/executions` `/config` `/run`）和 API 在未登录时 **重定向到 `/login`**。通过 Flask-Login 的 `@login_required` 装饰器实现。

### 5.4 用户数据关系

当前确认"全员共享，不区分用户"——因此 `skills` / `test_cases` / `executions` 表**不加 `user_id` 外键**。所有登录用户看到的是一样的数据。`users` 表只用于认证门禁。

---

## 6. Docker 化部署

### 6.1 Dockerfile

```dockerfile
FROM python:3.14-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt gunicorn psycopg2-binary
COPY . .
ENV PYTHONUNBUFFERED=1
ENV PYTHONUTF8=1
ENV FLASK_APP=skillut.web.app:create_app
EXPOSE 8000
CMD ["gunicorn", "-w", "4", "-b", "0.0.0.0:8000", "skillut.web.wsgi:app"]
```

### 6.2 docker-compose.yml

```yaml
version: '3.8'
services:
  db:
    image: postgres:16-alpine
    environment:
      POSTGRES_DB: skillut
      POSTGRES_USER: skillut
      POSTGRES_PASSWORD: ${DB_PASSWORD:-skillut}
    volumes:
      - pgdata:/var/lib/postgresql/data
    restart: unless-stopped

  app:
    build: .
    environment:
      DATABASE_URL: postgresql://skillut:${DB_PASSWORD:-skillut}@db:5432/skillut
      SECRET_KEY: ${SECRET_KEY:-change-me}
      SKILLUT_HOME: /data
    volumes:
      - rundata:/data
    depends_on:
      - db
    restart: unless-stopped

  nginx:
    image: nginx:alpine
    ports:
      - "80:80"
    volumes:
      - ./nginx.conf:/etc/nginx/conf.d/default.conf:ro
    depends_on:
      - app
    restart: unless-stopped

volumes:
  pgdata:
  rundata:
```

### 6.3 nginx.conf

```nginx
server {
    listen 80;
    client_max_body_size 64M;

    location /static/ {
        alias /app/skillut/web/static/;
    }

    location / {
        proxy_pass http://app:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }
}
```

### 6.4 WSGI 入口

```python
# skillut/web/wsgi.py
from .app import create_app
app = create_app()
```

### 6.5 ECS 部署命令

```bash
# 在 ECS 上
git clone <skill-ut-platform-repo>
cd skill-ut-platform
cp .env.example .env  # 编辑 SECRET_KEY / DB_PASSWORD / 可选 git token
docker compose up -d
```

---

## 7. 代码改动清单

### 7.1 新增文件

| 文件 | 说明 |
|---|---|
| `skillut/models.py` | SQLAlchemy 模型定义（Skill / TestCase / Execution / User / Setting） |
| `skillut/web/auth.py` | 登录/注册/登出蓝图 |
| `skillut/web/wsgi.py` | Gunicorn WSGI 入口 |
| `skillut/web/templates/login.html` | 登录页模板 |
| `skillut/web/templates/register.html` | 注册页模板（如开放） |
| `Dockerfile` | 容器构建文件 |
| `docker-compose.yml` | 多容器编排 |
| `nginx.conf` | Nginx 配置 |
| `.env.example` | 环境变量模板 |
| `requirements.txt` | 追加 `flask-login` `flask-sqlalchemy` `psycopg2-binary` `gunicorn` `alembic` |

### 7.2 修改文件

| 文件 | 改动 |
|---|---|
| `skillut/core/store.py` | 整体重写：SQLite + 线程锁 → SQLAlchemy ORM。所有 `_exec` / `_query` 改为 `db.session` 操作。保持接口契约（`list_skills`、`get_execution` 等方法签名不变）。 |
| `skillut/core/service.py` | `__init__` 适配新 store（传入 `db` 实例或全局）；`gitstore` 构建保留（依赖关系未变）。 |
| `skillut/web/app.py` | `create_app()`：初始化 `db.init_app(app)`、`login_manager.init_app(app)`、注册 auth 蓝图。增加 `@login_required` 保护。启动时 `db.create_all()`。 |
| `skillut/web/api.py` | 所有 API 端点加 `@login_required`。 |
| `skillut/cli.py` | 只保留本地调试相关命令（`serve` 不再用；`gitstore` 保留）。 |
| `skillut/core/__init__.py` | `Service` / `Store` 导入适配新接口。 |
| `skillut/__init__.py` | `_log_sink` / `_result_sink` 保留（后台执行日志持久化，仍需写 PG）。 |
| `.gitignore` | 追加 `.env` `docker-compose.override.yml`。 |

### 7.3 保留不动的模块

- `harness.py`：执行引擎，纯计算，不依赖存储层
- `render_report.py`：报告渲染，读结果 JSON，不依赖存储层
- `skillut/parser.py`：SKILL.md 解析，无存储依赖
- `skillut/runner.py`：执行运行器，无存储依赖
- `skillut/core/gitstore.py`：Git 操作客户端，依赖 `git` 命令，不依赖 SQLite，但 `rebuild_index()` 和 `materialize()` 需适配新的 ORM store 接口

### 7.4 需要删除的

| 文件 | 说明 |
|---|---|
| `start_web.sh` | 桌面启动脚本（被 docker-compose 替代） |
| `启动Web.bat` | Windows 启动脚本（被 docker-compose 替代） |

---

## 8. 分期交付

### P1 — 数据库 + 认证（先能跑通）
- SQLAlchemy 模型 + `store.py` 重写（保持 Service 层接口不变）
- `docker-compose.yml`（app + pg + nginx）
- 登录/注册/登出基础认证
- 本地 Docker `docker compose up` 验证全流程（上传 skill + 执行 + 看报告）
- **验收**：在浏览器登录 → 上传 skill → 执行 dry-run → 查看报告

### P2 — 完整性补齐
- 所有现有功能迁移测试（技能管理、用例编辑、执行停止/恢复、报告下载、配置页、doctor 自检）
- Git 化存储适配（PG 版 materialize / export）
- 环境变量配置文档化
- **验收**：在本地 Docker 里跑通全部已有功能的回归

### P3 — ECS 上线
- ECS 实例准备 + docker compose 部署
- 安全加固（`SECRET_KEY` 随机生成、`DB_PASSWORD` 非默认、HTTP → HTTPS）
- 域名/公网 IP 配置
- **验收**：多浏览器窗口同时登录、各自提交执行，数据共享正常

---

## 9. 多用户并发关键设计

| 场景 | 处理 |
|---|---|
| 两个用户同时上传不同 skill | `code` 唯一约束，后者报错 → 重命名后重传 |
| 两个用户同时编辑同一用例 | 最后写入覆盖（`updated_at` 记录，页面提示"已被他人修改"） |
| 两个用户同时对同一 skill 提交执行 | 各自独立的 execution 行，互不影响 |
| A 正在执行中，B 尝试删除该 skill | 外键约束阻止删除（`ON DELETE RESTRICT`），提示"有执行进行中" |
| 两人同时登录同一账号 | 不阻止（默认），可通过配置限制单会话 |

---

## 10. 决策记录（2026-12-25 已确认）

| 事项 | 结论 |
|---|---|
| 用户注册 | **仅管理员创建**——不开通 `/register`，管理员通过 CLI 或直接插 `users` 表建账号 |
| PostgreSQL | **ECS 上 Docker PG 容器**——`docker compose` 里 `db` 服务，数据卷持久化，自行备份 |
| ECS | **已有 ECS**——操作系统/规格由用户提供 |
| 网络接入 | **先用 IP + HTTP**——暂不配置域名和 SSL，先跑通功能 |
| 产物仓库 token | **环境变量 `SKILLUT_GIT_TOKEN`**（Docker 部署首选）；Web 配置页保留作备选 |
| 多机 Git 化方案 | **暂停**，等 PG 部署上线稳定后继续