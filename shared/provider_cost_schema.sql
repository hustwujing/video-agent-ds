CREATE TABLE provider_cost_events (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '无业务意义聚簇主键',
  attempt_id BIGINT NOT NULL COMMENT '原供应商请求主键',
  revision BIGINT NOT NULL COMMENT '单请求成本版本，从一开始',
  account_scope VARCHAR(96) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '供应商与计费账户唯一范围',
  evidence VARCHAR(96) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '稳定账单行或估算凭证号',
  kind VARCHAR(12) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '估算、确认扣费或冲正',
  unit VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '原始币种或供应商计量单位',
  amount DECIMAL(18,6) NOT NULL COMMENT '本次凭证金额，冲正也使用正数',
  confirmed DECIMAL(18,6) NULL COMMENT '原确认金额，尚无证据时为空',
  reversed_amount DECIMAL(18,6) NOT NULL COMMENT '已确认的累计冲正金额',
  is_deleted TINYINT(1) NOT NULL DEFAULT 0 COMMENT '归档保留，禁止复用凭据',
  ctime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '记录创建时间',
  mtime DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '记录更新时间',
  PRIMARY KEY(id),
  UNIQUE KEY uk_cost_attempt(attempt_id,revision) COMMENT '原请求顺序和最新成本',
  UNIQUE KEY uk_cost_evidence(account_scope,evidence) COMMENT '同账户同凭证只记一次',
  CHECK (revision>0 AND amount>=0 AND reversed_amount>=0),
  CHECK ((kind='estimate' AND confirmed IS NULL AND reversed_amount=0)
      OR (kind='charge' AND confirmed IS NOT NULL AND confirmed=amount AND reversed_amount=0)
      OR (kind='reverse' AND confirmed IS NOT NULL AND amount>0 AND reversed_amount BETWEEN amount AND confirmed))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='供应商原请求成本与冲正凭证，只追加';
