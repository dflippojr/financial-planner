#!/bin/sh
set -eu

schedule=${BACKUP_CRON:-30 3 * * *}
python3 /opt/financial-planner/validate_cron.py "$schedule"

umask 077
printf '%s %s\n' "$schedule" 'OPERATOR_AUDIT_ACTOR=scheduler /opt/financial-planner/backup.sh >>/proc/1/fd/1 2>>/proc/1/fd/2' > /etc/crontabs/root

echo "Backup scheduler started with TZ=${TZ:-UTC} and schedule: $schedule"
exec crond -f -l 2
