# Mars API

分层 FastAPI Web 工程，使用 SQLAlchemy 2.x 和 psycopg 3 同步访问 PostgreSQL，并使用 Alembic 管理表结构迁移。数据库访问配置位于 `app/db/`，业务逻辑和数据库操作由 `app/services/` 负责；Redis 目前仅预留目录，未添加依赖或访问实现。

下文目录图展示初始工程的核心结构。当前业务、接口和模型见 [系统设计](SYSTEM_DESIGN.md)，工程约定见 [项目总纲](PROJECT_OVERVIEW.md) 和 [编码规约](CODING_GUIDELINES.md)。

App 接入可从 [端到端业务流程](SYSTEM_DESIGN.md#端到端业务流程) 开始。首页查 [首次引导与首页调用顺序](SYSTEM_DESIGN.md#首次引导与首页调用顺序)，录音及附件查 [统一素材上传](SYSTEM_DESIGN.md#按会话或话题统一申请素材上传)。

## 目录结构

```text
mars-api/
├── app/
│   ├── main.py                 # 应用入口、应用工厂与资源释放
│   ├── core/
│   │   └── config.py           # .env / 环境变量配置
│   ├── api/                    # API 接口定义
│   │   ├── router.py           # 路由汇总
│   │   └── endpoints/
│   │       ├── health.py       # 健康检查接口
│   │       └── users.py        # t_user 全量查询接口
│   ├── schemas/                # Pydantic 请求与响应模型
│   │   ├── health.py
│   │   └── user.py
│   ├── models/                 # SQLAlchemy 数据库表模型
│   │   ├── base.py             # DeclarativeBase 基类
│   │   └── t_user.py           # 现有 t_user 表模型
│   ├── services/               # 业务实现
│   │   ├── health_service.py
│   │   └── user_service.py
│   └── db/                     # 数据库与中间件访问
│       ├── database.py         # PostgreSQL Engine、连接池、Session
│       └── redis/              # Redis（预留）
├── migrations/                # Alembic 迁移环境
│   ├── env.py
│   ├── script.py.mako
│   └── versions/              # 迁移版本（暂无业务表迁移）
├── tests/                     # 会话事务、迁移与启动验证
├── alembic.ini
├── .env.example
├── pyproject.toml             # 项目元数据与依赖
├── uv.lock                    # 锁定依赖，提交到 Git
└── README.md
```

各 Python 包包含 `__init__.py`，上方结构中省略展示。项目不设 Repository 层；Service 直接使用注入的 SQLAlchemy Session 访问数据库。

API 层处理 HTTP 请求、参数校验和响应转换，通过依赖注入调用 Service。Service 实现业务逻辑、直接访问数据库并管理事务，连接池与会话配置集中在 `db/database.py`。

## 安装与启动

要求 Python 3.10 或更高版本。在项目根目录执行：

```bash
uv sync
# 仅在首次初始化时创建 .env；已有配置不会被覆盖
test -f .env || cp .env.example .env
uv run uvicorn app.main:app --reload
```

启动后可访问：

- Swagger 文档：http://127.0.0.1:8000/docs
- ReDoc 文档：http://127.0.0.1:8000/redoc
- 健康检查：http://127.0.0.1:8000/api/health
- 用户列表：http://127.0.0.1:8000/api/users

```bash
curl http://127.0.0.1:8000/api/health
# {"status":"ok"}
```

健康检查仅表示应用存活，不检查数据库或 Redis。

`GET /api/users` 从 `t_user` 表按 `id` 升序返回全部行和全部字段，包括 `is_del=true` 的记录；该接口没有分页。请求时需要数据库连接可用。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/health` | 应用存活检查，不访问数据库 |
| `GET` | `/api/users` | 查询 `t_user` 全部记录，按 `id` 升序排列 |

### 统一启动 API 和 Worker

在项目根目录执行：

```powershell
uv run python -m app.run_stack
```

默认启动 API（`127.0.0.1:8000`）及记忆抽取、记忆复验、换装三个常驻 Worker，共用项目的 `.env`。在同一终端按 `Ctrl+C` 停止整组。API 停止接收新请求，Worker 完成正在处理的任务后退出。默认最多等待 60 秒，可用 `--shutdown-timeout` 调整。子进程意外退出时，启动器显示进程名和退出状态，并关闭整组。

全量启动要求记忆抽取 Worker 至少有一个可用的文本或 ASR Provider。只联调换装时可执行 `uv run python -m app.run_stack --workers product_experience`，同时启动 API 和换装 Worker。可用 `--host`、`--port` 和 `--log-config` 配置 API。统一入口使用单个 Uvicorn 进程，热重载仍可用独立 API 命令。

换装 API 登记任务并返回 `202` 和 `preview_id`。单独部署时以 `uv run python -m app.workers.product_experience` 启动 Worker，负责领取任务、生成、核销和定期清理。也可用 `uv run python -m app.workers.product_experience_cleanup` 手动清理，`--limit` 指定单批上限。

从旧版升级时，先停止旧换装 Worker 和 API，再执行 `uv run alembic upgrade head`。迁移 `20261213_01` 会关闭旧轮次、取消未完成任务并释放旧版权益占用。历史核销、作品和分享数据留在数据库。App 使用 `/api/product-experiences` 下的接口。

### 启用 HTTP 访问日志

在项目根目录打开 PowerShell，创建日志目录并用 [logging.json](logging.json) 启动 Uvicorn。

```powershell
New-Item -ItemType Directory -Path .\logs -Force | Out-Null
uv run uvicorn app.main:app --log-config .\logging.json
```

在另一个 PowerShell 终端请求健康检查并实时查看日志。按 Ctrl+C 结束查看。

```powershell
Invoke-RestMethod http://127.0.0.1:8000/api/health
Get-Content .\logs\access.log -Tail 20 -Wait
```

查找当前日志及轮转备份中的好友确认请求。

```powershell
Select-String -Path .\logs\access.log* -Pattern 'POST /api/users/me/relationships/\d+/accept'
```

访问日志记录服务器本地时间、客户端地址、请求行和 HTTP 状态码。单个日志文件接近 10 MiB 时轮转，最多保留 5 个备份。服务启动和错误日志显示在启动终端。请求行包含查询字符串和路径中的 Mock 存储签名令牌。应用层用户 ID 无法从该日志读取。生成的 `logs/` 目录由 Git 忽略。

## 数据库配置

在 `.env` 中配置现有 PostgreSQL 数据库连接及连接池参数：

```dotenv
POSTGRES_HOST=127.0.0.1
POSTGRES_PORT=5432
POSTGRES_USER=mars
POSTGRES_PASSWORD=your_password
POSTGRES_DATABASE=mars
DB_POOL_SIZE=5
DB_MAX_OVERFLOW=10
DB_POOL_TIMEOUT=30
DB_POOL_RECYCLE=1800
DB_CONNECT_TIMEOUT=10
DB_ECHO=false
```

配置文件固定从项目根目录读取，系统环境变量优先于 `.env`。`.env` 不提交到 Git。密码按原始值填写，应用通过 SQLAlchemy `URL.create` 构造连接 URL，无需手动 URL 编码；在 `.env` 中含 `#` 等特殊字符的密码应按 dotenv 格式加引号。

`POSTGRES_PORT`、连接池大小、超时和回收周期有默认值，具体可配置项及默认值见 `.env.example` 和 `app/core/config.py`。`DB_ECHO` 默认关闭，SQL 参数不会写入日志。

PostgreSQL 数据库和账号需要预先创建；Alembic 负责管理库内的表结构，不创建数据库或账号。应用启动只初始化 Engine，不主动连接数据库、不自动建表，未运行 PostgreSQL 时仍可访问健康检查和接口文档。关闭应用时释放连接池。

## 使用数据库会话

在接口中通过 `Depends(get_db)` 注入会话，再传给 Service：

```python
from typing import Annotated

from fastapi import Depends
from sqlalchemy.orm import Session

from app.db.database import get_db

DbSession = Annotated[Session, Depends(get_db)]
```

每个请求使用独立的 Session，请求结束后关闭会话，未提交的事务会回滚。`get_db` 不会自动提交。Service 中的写操作应使用 `with session.begin():` 管理提交和异常回滚。

当前使用同步数据库驱动，访问数据库的接口应使用普通 `def`，避免在 `async def` 中直接执行阻塞操作。数据库表模型继承 `app.models.Base`；接口请求和响应模型定义在 `app/schemas/`。

## 数据库迁移

`app/models/t_user.py` 定义现有 PostgreSQL `public.t_user` 表的模型，并在 `app/models/__init__.py` 中导入，供 Alembic 发现。Alembic 仅将代码中由 `Base.metadata` 管理的表纳入自动比对，不会为数据库中其他未管理的表生成删除迁移。新增或修改模型后，确保在 `app/models/__init__.py` 中导入，再连接 PostgreSQL 执行：

```bash
# 根据模型与数据库的差异生成迁移脚本，需要连接数据库
uv run alembic revision --autogenerate -m "describe schema change"

# 检查 migrations/versions/ 下生成的脚本后执行
uv run alembic upgrade head

# 查看当前数据库版本，需要连接数据库
uv run alembic current

# 回退一个迁移版本，执行前确认对应 downgrade 内容
uv run alembic downgrade -1
```

不连接数据库也可以查看迁移历史，或输出已有迁移的 SQL：

```bash
uv run alembic history
uv run alembic upgrade head --sql
```

全新的空 PostgreSQL 库先通过 `psql` 应用仓库内的 `migrations/bootstrap_t_user.sql`，再执行 `uv run alembic upgrade head`。SQL 保留第一条迁移依赖的初始表结构，后续的头像、注册和其他功能继续由迁移升级。已有 `t_user` 的数据库按现有接管流程核对版本和结构。

```text
psql -h <host> -p <port> -U <user> -d <database> -v ON_ERROR_STOP=1 -f migrations/bootstrap_t_user.sql
uv run alembic upgrade head
```

## 验证

```bash
uv run pytest
```

默认测试使用临时 SQLite，不访问 PostgreSQL。录音接口另有真实 PostgreSQL 集成测试，执行前会写入测试数据并保留数据和本地媒体文件。需要连接 `.env` 数据库时，明确设置开关运行：

```powershell
$env:RUN_RECORDING_MEDIA_INTEGRATION = "1"
uv run pytest -s tests/test_recording_media.py
```

该集成测试强制使用本地 Mock 存储，不调用真实 OSS。测试记录和 `.local-media/` 文件不会自动清理。

## 添加业务模块

1. 在 `schemas/` 下定义请求和响应模型。
2. 如需持久化，在 `models/` 定义表模型并在 `models/__init__.py` 导入。
3. 在 `services/` 实现业务逻辑、数据库读写及事务。
4. 在 `api/endpoints/` 定义接口，通过 `Depends` 注入会话及 Service。
5. 在 `api/router.py` 注册模块路由，并按需生成、执行表结构迁移。

### 权益生命周期 Worker

`uv run python -m app.run_stack` 默认也会启动 `benefits` Worker。它每 60 秒检查一次权益过期、无人确认预约和企业服务地点开放状态；可通过 `--interval-seconds` 调整周期。独立运行可用 `uv run python -m app.workers.benefits`，执行单轮检查用 `uv run python -m app.workers.benefits --once`。关闭主进程时该 Worker 与其他受管进程一同退出。
