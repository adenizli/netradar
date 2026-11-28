#!/usr/bin/env bash
# 24-hour receiver soak on the production station (issue #20). Run on the Pi.
#
#   bash scripts/soak.sh start [--hours 24]   check readiness, record commit/config, start the clock
#   bash scripts/soak.sh fault "<label>"      declare a fault injection *before* performing it
#   bash scripts/soak.sh status               elapsed time of the current soak
#   bash scripts/soak.sh report [args...]     write report.json/report.md (extra args go to
#                                             tools/soak_report.py, e.g. --station-lat/--station-lon)
#
# The soak uses the real netradar.service and real RF; it only reads what the station
# already records (metrics history, restart and deployment logs, station events). The
# report says PASS only after the full duration was actually observed.
set -Eeuo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LOG_DIR="${NETRADAR_LOG_DIR:-$HOME/netradar-logs}"
SOAK_ROOT="$LOG_DIR/soak"
CURRENT="$SOAK_ROOT/current"
ENV_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/netradar.env"

info() { printf '[soak] %s\n' "$*"; }
die() { printf '[soak] HATA: %s\n' "$*" >&2; exit 1; }

env_value() {
    local key="$1" line value=""
    [[ -f "$ENV_FILE" ]] || return 0
    while IFS= read -r line; do
        [[ "$line" == "$key="* ]] && value="${line#"$key="}"
    done < "$ENV_FILE"
    printf '%s' "$value"
}

start() {
    local hours=24 id dir model
    [[ "${1:-}" != "--hours" ]] || hours="${2:?--hours needs a value}"
    [[ "$hours" =~ ^[0-9]+([.][0-9]+)?$ ]] || die "Geçersiz süre: $hours"
    if [[ -e "$CURRENT/meta.json" ]] && [[ ! -e "$CURRENT/report.final" ]]; then
        info "Uyarı: önceki soak ($(readlink "$CURRENT" || true)) raporlanmadı; yenisi başlatılıyor."
    fi
    info "Alıcı hazır mı? (en fazla 2 dk)"
    python3 "$ROOT/tools/receiver_ready.py" --timeout 120 --settle 20 ||
        die "Alıcı hazır değil; soak başlatılmadı. Önce: bash scripts/pi_install_service.sh --status"
    if [[ "$(env_value NETRADAR_AUTO_UPDATE)" != "0" ]]; then
        info "Uyarı: otomatik güncelleme açık. Soak sırasında yeni bir dağıtım commit'i değiştirir;"
        info "        ~/.config/netradar.env içine NETRADAR_AUTO_UPDATE=0 yazmanız önerilir."
    fi
    id="$(date -u +%Y%m%dT%H%M%SZ)"
    dir="$SOAK_ROOT/$id"
    mkdir -p "$dir"
    model="$(tr -d '\0' < /proc/device-tree/model 2>/dev/null || uname -m)"
    SOAK_HOURS="$hours" SOAK_COMMIT="$(git -C "$ROOT" rev-parse HEAD)" \
    SOAK_BRANCH="$(git -C "$ROOT" symbolic-ref --quiet --short HEAD || echo detached)" \
    SOAK_DIRTY="$([[ -z "$(git -C "$ROOT" status --porcelain --untracked-files=no)" ]] && echo 0 || echo 1)" \
    SOAK_GAIN="$(env_value NETRADAR_GAIN_DB)" SOAK_MODEL="$model" SOAK_KERNEL="$(uname -r)" \
    SOAK_AUTO_UPDATE="$(env_value NETRADAR_AUTO_UPDATE)" SOAK_CHANNEL="$(env_value NETRADAR_UPDATE_BRANCH)" \
    python3 - "$dir/meta.json" <<'PY'
import json, os, sys, time
env = os.environ
meta = {
    "schema": "netradar.soak_meta/1",
    "started_at_unix": round(time.time(), 3),
    "hours": float(env["SOAK_HOURS"]),
    "commit": env["SOAK_COMMIT"], "branch": env["SOAK_BRANCH"], "dirty": env["SOAK_DIRTY"] == "1",
    "host": {"model": env["SOAK_MODEL"], "kernel": env["SOAK_KERNEL"]},
    "config": {
        "gain_db": env["SOAK_GAIN"] or "35 (default)", "sample_rate_hz": 2000000,
        "center_frequency_hz": 1090000000, "chunk_samples": 8192, "queue_max_chunks": 64,
        "stall_timeout_seconds": 10, "auto_update": env["SOAK_AUTO_UPDATE"] or "1 (default)",
        "update_channel": env["SOAK_CHANNEL"] or "stable (default)",
    },
    "faults": [],
}
with open(sys.argv[1], "w") as handle:
    json.dump(meta, handle, indent=2)
PY
    ln -sfn "$id" "$CURRENT"
    info "Soak başladı: $dir ($hours saat). Bitince: bash scripts/soak.sh report"
}

fault() {
    [[ -n "${1:-}" ]] || die "Kullanım: soak.sh fault \"<etiket>\" (hatayı uygulamadan hemen önce)"
    [[ -f "$CURRENT/meta.json" ]] || die "Çalışan soak yok: bash scripts/soak.sh start"
    python3 - "$CURRENT/meta.json" "$1" <<'PY'
import json, sys, time
path, label = sys.argv[1], sys.argv[2]
meta = json.load(open(path))
meta["faults"].append({"at_unix": round(time.time(), 3), "label": label})
json.dump(meta, open(path, "w"), indent=2)
PY
    info "Hata kaydedildi: $1. Şimdi uygulayın; rapor bu andan sonraki 10 dk içindeki yeniden başlatmayı açıklanmış sayar."
}

status() {
    [[ -f "$CURRENT/meta.json" ]] || die "Çalışan soak yok."
    python3 - "$CURRENT/meta.json" <<'PY'
import json, sys, time
meta = json.load(open(sys.argv[1]))
elapsed = (time.time() - meta["started_at_unix"]) / 3600
print(f"[soak] commit {meta['commit'][:12]}, {elapsed:.2f} / {meta['hours']:.0f} saat, "
      f"{len(meta['faults'])} bildirilmiş hata")
PY
}

report() {
    [[ -f "$CURRENT/meta.json" ]] || die "Çalışan soak yok."
    local rc=0
    python3 "$ROOT/tools/soak_report.py" --meta "$CURRENT/meta.json" --log-dir "$LOG_DIR" \
        --out-dir "$CURRENT" "$@" || rc=$?
    case "$rc" in
        0) touch "$CURRENT/report.final"; info "PASS: tüm ölçülen kapılar geçti." ;;
        3) info "INCOMPLETE: gereken süre henüz gözlenmedi; bu bir geçme değildir." ;;
        1) info "FAIL: en az bir kapı başarısız; rapora bakın." ;;
        *) die "Rapor oluşturulamadı (çıkış $rc)." ;;
    esac
    info "Rapor: $CURRENT/report.md"
    return 0
}

case "${1:-}" in
    start) shift; start "$@" ;;
    fault) shift; fault "$@" ;;
    status) status ;;
    report) shift; report "$@" ;;
    *) die "Kullanım: soak.sh start|fault|status|report" ;;
esac
