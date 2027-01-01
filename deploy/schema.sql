-- PostgreSQL 租户元数据表结构
-- 对应 app/tenancy/store_pg.py 的 init_schema() 与 _row_to_config() 列顺序。
-- 两种执行方式：
--   1) docker-compose 首次启动时自动执行：挂载到 /docker-entrypoint-initdb.d/（见 docker-compose.yml）
--   2) 手动执行：psql -h localhost -U kb_user -d enterprise_kb -f deploy/schema.sql
-- 生产环境应改用 Alembic 管理迁移（版本化、可回滚），这里用纯 SQL 是为了零额外依赖。

-- 列顺序至关重要：store_pg.py 的 _row_to_config() 用 SELECT * 按位置解包。
-- 新增列请追加在末尾，并同步改 _row_to_config()，否则列错位会导致配置串台。
CREATE TABLE IF NOT EXISTS tenants (
    tenant_id           TEXT PRIMARY KEY,
    name                TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT 'active',   -- active / suspended
    allowed_source_types JSONB,                           -- NULL 表示不限制；JSON 数组
    max_documents       INTEGER,                          -- NULL 表示不限
    overrides           JSONB NOT NULL DEFAULT '{}',      -- 租户级差异覆盖
    type_overrides      JSONB NOT NULL DEFAULT '{}',      -- {'pdf': {...}, 'video': {...}}
    doc_overrides       JSONB NOT NULL DEFAULT '{}'       -- {'doc_id': {...}}
);

-- 状态过滤索引：租户列表/校验高频按 status 查，状态值少，B-tree 足够。
CREATE INDEX IF NOT EXISTS idx_tenants_status ON tenants (status);

-- 初始租户：与 app/tenancy/registry.py 的 default_registry() 保持一致。
-- ON CONFLICT DO NOTHING 保证重复执行幂等（docker 容器重建时不会报错/覆盖自定义配置）。
INSERT INTO tenants (tenant_id, name, status, allowed_source_types, max_documents,
                     overrides, type_overrides, doc_overrides) VALUES
    ('default', '默认租户', 'active', NULL, NULL, '{}', '{}', '{}'),
    ('law_firm', '某某律师事务所', 'active', NULL, NULL,
     '{"chunk_size": 300, "chunk_overlap": 30, "top_k": 20}',
     '{"pdf": {"chunk_size": 400}}', '{}'),
    ('startup', '初创公司', 'active', '["pdf", "md", "txt"]', 50, '{}', '{}', '{}')
ON CONFLICT (tenant_id) DO NOTHING;

-- 账号表（USER_STORE_BACKEND=pg 时使用）：用户名密码登录。
-- 密码只存 PBKDF2 哈希；token_version 在改密/重置密码时 +1，让旧 JWT 立即失效。
-- 不预置任何账号：首次部署用 scripts/create_user.py 创建管理员。
CREATE TABLE IF NOT EXISTS users (
    username           TEXT PRIMARY KEY,
    tenant_id          TEXT NOT NULL,
    password_hash      TEXT NOT NULL,                 -- SSO 账号为 '!'（不可密码登录）
    role               TEXT NOT NULL DEFAULT 'user',  -- user / admin
    status             TEXT NOT NULL DEFAULT 'active',-- active / disabled
    token_version      INTEGER NOT NULL DEFAULT 0,
    created_at         DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at         DOUBLE PRECISION NOT NULL DEFAULT 0,
    email              TEXT NOT NULL DEFAULT '',
    auth_source        TEXT NOT NULL DEFAULT 'local', -- local（账号密码） / oidc（SSO）
    external_subject   TEXT NOT NULL DEFAULT '',      -- IdP 的 sub（SSO 账号唯一稳定标识）
    mfa_enabled        BOOLEAN NOT NULL DEFAULT FALSE,-- 是否已绑定 TOTP
    mfa_secret         TEXT NOT NULL DEFAULT '',      -- TOTP base32 密钥（生产建议字段级加密/KMS）
    mfa_recovery_codes TEXT NOT NULL DEFAULT '[]',    -- 恢复码哈希 JSON 数组（一次性）
    mfa_last_step      INTEGER NOT NULL DEFAULT 0,    -- 最近通过的 TOTP 时间步，防重放
    email_verified     BOOLEAN NOT NULL DEFAULT FALSE -- 邮箱是否已通过验证链接确认
);
CREATE INDEX IF NOT EXISTS idx_users_tenant ON users (tenant_id);
-- 老库升级：补 MFA / SSO / 邮箱字段（幂等）
ALTER TABLE users ADD COLUMN IF NOT EXISTS email TEXT NOT NULL DEFAULT '';
ALTER TABLE users ADD COLUMN IF NOT EXISTS auth_source TEXT NOT NULL DEFAULT 'local';
ALTER TABLE users ADD COLUMN IF NOT EXISTS external_subject TEXT NOT NULL DEFAULT '';
ALTER TABLE users ADD COLUMN IF NOT EXISTS mfa_enabled BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE users ADD COLUMN IF NOT EXISTS mfa_secret TEXT NOT NULL DEFAULT '';
ALTER TABLE users ADD COLUMN IF NOT EXISTS mfa_recovery_codes TEXT NOT NULL DEFAULT '[]';
ALTER TABLE users ADD COLUMN IF NOT EXISTS mfa_last_step INTEGER NOT NULL DEFAULT 0;
ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verified BOOLEAN NOT NULL DEFAULT FALSE;
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_external_subject
    ON users (auth_source, external_subject) WHERE external_subject <> '';
-- 邮箱全局唯一（忽略大小写，空串不参与）：找回密码靠邮箱定位账号
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email
    ON users (lower(email)) WHERE email <> '';

-- 安全审计日志（AUDIT_LOG_BACKEND=pg 时使用）：只追加，应用层不提供修改/删除接口。
CREATE TABLE IF NOT EXISTS auth_audit_logs (
    id         BIGSERIAL PRIMARY KEY,
    ts         DOUBLE PRECISION NOT NULL,
    action     TEXT NOT NULL,                  -- login_success / password_changed / mfa_enabled ...
    actor      TEXT NOT NULL DEFAULT '',       -- 发起人账号（匿名事件为空）
    target     TEXT NOT NULL DEFAULT '',       -- 被操作账号
    tenant_id  TEXT NOT NULL DEFAULT '',
    ip         TEXT NOT NULL DEFAULT '',
    outcome    TEXT NOT NULL DEFAULT 'success',-- success / failure / denied
    detail     TEXT NOT NULL DEFAULT '{}'      -- JSON 附加信息（不含任何密钥/口令）
);
CREATE INDEX IF NOT EXISTS idx_auth_audit_ts ON auth_audit_logs (ts DESC);
CREATE INDEX IF NOT EXISTS idx_auth_audit_action ON auth_audit_logs (action);
CREATE INDEX IF NOT EXISTS idx_auth_audit_target ON auth_audit_logs (target);

-- 文档元数据（DOCUMENT_STORE_BACKEND=pg 时使用）。
-- 与原文(MinIO)、向量(Milvus)分离：关系库只管元数据 + 建库状态，各司其职。
-- (tenant_id, doc_id) 主键保证同一文档不重复；(tenant_id, content_hash) 索引支撑内容判重。
CREATE TABLE IF NOT EXISTS documents (
    doc_id        TEXT NOT NULL,
    tenant_id     TEXT NOT NULL,
    filename      TEXT NOT NULL DEFAULT '',
    source_type   TEXT NOT NULL DEFAULT '',
    size_bytes    INTEGER NOT NULL DEFAULT 0,
    chunk_count   INTEGER NOT NULL DEFAULT 0,
    status        TEXT NOT NULL DEFAULT 'ready',       -- ready / failed / pending 等状态机
    error         TEXT NOT NULL DEFAULT '',
    created_at    DOUBLE PRECISION NOT NULL DEFAULT 0, -- Unix 秒，与 DocumentInfo 一致
    content_hash  TEXT NOT NULL DEFAULT '',            -- SHA256，内容判重
    namespace     TEXT NOT NULL DEFAULT '',            -- 入库时的索引版本，删除按它精准删向量
    PRIMARY KEY (tenant_id, doc_id)
);
CREATE INDEX IF NOT EXISTS idx_documents_hash ON documents (tenant_id, content_hash);
