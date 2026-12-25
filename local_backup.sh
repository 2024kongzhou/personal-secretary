#!/bin/bash
# 小雅数据备份：本地打包 + 上传天翼云盘(经OpenList Crypt加密挂载) + 保留策略
set -e
TS=$(date +%Y%m%d_%H%M%S)
BAK_DIR="/vol1/1000/personal-secretary/backups"
ZIP_FILE="${BAK_DIR}/backup_${TS}.zip"
LOG="/vol1/1000/personal-secretary/data/logs/backup.log"
mkdir -p "${BAK_DIR}" "$(dirname $LOG)"

# 1) 本地打包（排除备份目录本身）
cd /vol1/1000/personal-secretary/data
zip -r "${ZIP_FILE}" . --exclude "./backups/*" -q
SIZE=$(du -sh "${ZIP_FILE}" | cut -f1)
echo "$(date -Iseconds) OK: 本地备份 backup_${TS}.zip [${SIZE}]" >> "${LOG}"

# 2) 上传天翼云盘（OpenList WebDAV，/dav/backup 是 Crypt 加密挂载→落盘为密文）
CLOUD_NAME="secretary_backup_${TS}.zip"
CLOUD_URL="http://127.0.0.1:5244/dav/backup/${CLOUD_NAME}"
DAV_USER="admin:OlVault2026"
CODE=$(curl -s -m 180 -X PUT "${CLOUD_URL}" -u "${DAV_USER}" --data-binary @"${ZIP_FILE}" -o /dev/null -w '%{http_code}' || echo "000")
if echo "$CODE" | grep -qE '^(200|201|204)$'; then
  echo "$(date -Iseconds) OK: 云端上传 ${CLOUD_NAME} [${SIZE}]" >> "${LOG}"
else
  echo "$(date -Iseconds) ERR: 云端上传失败 ${CLOUD_NAME} HTTP ${CODE}" >> "${LOG}"
fi

# 3) 本地只保留最近5个
ls -t "${BAK_DIR}"/backup_*.zip 2>/dev/null | tail -n +6 | xargs -r rm -f

# 4) 云端只保留最近10个
PROP=$(curl -s -m 30 -X PROPFIND "http://127.0.0.1:5244/dav/backup/" -u "${DAV_USER}" -H "Depth: 1" 2>/dev/null || true)
echo "$PROP" | grep -oE 'secretary_backup_[0-9_]+\.zip' | sort -u | head -n -10 | while read -r old; do
  curl -s -m 60 -X DELETE "http://127.0.0.1:5244/dav/backup/${old}" -u "${DAV_USER}" -o /dev/null 2>/dev/null || true
  echo "$(date -Iseconds) INFO: 云端清理旧备份 ${old}" >> "${LOG}"
done

echo "备份完成: ${ZIP_FILE} [${SIZE}]"
