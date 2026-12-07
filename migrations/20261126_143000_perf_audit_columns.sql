-- Non-prod performance / quality audit columns.
-- Schema is identical in every environment; prod leaves these NULL.
-- Safe to re-run: each ALTER is skipped when the column already exists.
-- Prefer ALGORITHM=INSTANT when the server supports it; otherwise INPLACE, LOCK=NONE.

-- Events.durationMs
SET @col := (
  SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'Events' AND COLUMN_NAME = 'durationMs'
);
SET @sql := IF(@col = 0,
  'ALTER TABLE `Events` ADD COLUMN `durationMs` INT UNSIGNED NULL, ALGORITHM=INPLACE, LOCK=NONE',
  'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- Events.memPeakKb
SET @col := (
  SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'Events' AND COLUMN_NAME = 'memPeakKb'
);
SET @sql := IF(@col = 0,
  'ALTER TABLE `Events` ADD COLUMN `memPeakKb` INT UNSIGNED NULL, ALGORITHM=INPLACE, LOCK=NONE',
  'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- versions.stageMetrics
SET @col := (
  SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'versions' AND COLUMN_NAME = 'stageMetrics'
);
SET @sql := IF(@col = 0,
  'ALTER TABLE `versions` ADD COLUMN `stageMetrics` JSON NULL, ALGORITHM=INPLACE, LOCK=NONE',
  'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- versions.initialLevel
SET @col := (
  SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'versions' AND COLUMN_NAME = 'initialLevel'
);
SET @sql := IF(@col = 0,
  'ALTER TABLE `versions` ADD COLUMN `initialLevel` SMALLINT NULL, ALGORITHM=INPLACE, LOCK=NONE',
  'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- versions.rewriteApplied
SET @col := (
  SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'versions' AND COLUMN_NAME = 'rewriteApplied'
);
SET @sql := IF(@col = 0,
  'ALTER TABLE `versions` ADD COLUMN `rewriteApplied` BOOLEAN NULL, ALGORITHM=INPLACE, LOCK=NONE',
  'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- versions.vocabMissRate
SET @col := (
  SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'versions' AND COLUMN_NAME = 'vocabMissRate'
);
SET @sql := IF(@col = 0,
  'ALTER TABLE `versions` ADD COLUMN `vocabMissRate` DECIMAL(5,4) NULL, ALGORITHM=INPLACE, LOCK=NONE',
  'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- versions.phonicsMissRate
SET @col := (
  SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'versions' AND COLUMN_NAME = 'phonicsMissRate'
);
SET @sql := IF(@col = 0,
  'ALTER TABLE `versions` ADD COLUMN `phonicsMissRate` DECIMAL(5,4) NULL, ALGORITHM=INPLACE, LOCK=NONE',
  'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- versions.coverageDetail
SET @col := (
  SELECT COUNT(*) FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'versions' AND COLUMN_NAME = 'coverageDetail'
);
SET @sql := IF(@col = 0,
  'ALTER TABLE `versions` ADD COLUMN `coverageDetail` JSON NULL, ALGORITHM=INPLACE, LOCK=NONE',
  'SELECT 1');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;
