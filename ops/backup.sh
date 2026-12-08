#!/bin/sh
# Nightly pg_dump at BACKUP_HOUR (local TZ), keep the newest BACKUP_KEEP dumps.
# Records the result in system_state('last_backup') so /admin/status can show it.
set -u
mkdir -p /backups
record() {
  psql -q -v ON_ERROR_STOP=1 -c "INSERT INTO system_state(key, value) VALUES ('last_backup', '$1'::jsonb)
    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now();" >/dev/null 2>&1 || true
}
run_backup() {
  ts=$(date +%Y%m%d-%H%M%S)
  out="/backups/travel_director-$ts.dump"
  if pg_dump -Fc -f "$out.partial" && mv "$out.partial" "$out"; then
    size=$(wc -c < "$out")
    echo "backup ok: $out ($size bytes)"
    record "{\"ok\": true, \"file\": \"$(basename "$out")\", \"bytes\": $size, \"at\": \"$(date -Iseconds)\"}"
  else
    rm -f "$out.partial"
    echo "backup FAILED" >&2
    record "{\"ok\": false, \"at\": \"$(date -Iseconds)\"}"
  fi
  ls -1t /backups/travel_director-*.dump 2>/dev/null | tail -n +$((BACKUP_KEEP + 1)) | xargs -r rm -f
}
[ "${1:-}" = "now" ] && { run_backup; exit 0; }
echo "backup scheduler: daily at ${BACKUP_HOUR}:00 $(date +%Z), keeping ${BACKUP_KEEP}"
while true; do
  now=$(date +%s)
  target=$(date -d "$(date +%Y-%m-%d) ${BACKUP_HOUR}:00:00" +%s 2>/dev/null)
  [ "$target" -le "$now" ] && target=$((target + 86400))
  sleep $((target - now))
  run_backup
  sleep 60
done
