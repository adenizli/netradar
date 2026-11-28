#!/usr/bin/env bash
# One command on Mac starts Pi RTL-SDR, FastAPI and the local NetRadar interface.
set -Eeuo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"
RUNTIME="$ROOT/.netradar-run"
PI_STATE="$RUNTIME/pi"
# Receiver ownership: an exclusive flock(2) on this file, held on fd 9 by the launcher.
# The file is never unlinked or replaced. PID/session files in $PI_STATE are metadata.
LOCK_FILE="$RUNTIME/launcher.lock"
BACKEND="http://127.0.0.1:8000"
RADAR="http://127.0.0.1:5173"

info() { printf '[NetRadar] %s\n' "$*"; }
die() { printf '[NetRadar] HATA: %s\n' "$*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || die "'$1' bulunamadı. $2"; }
ready() { curl --fail --silent --max-time 2 "$1" >/dev/null 2>&1; }

wait_for_exit() {
    local pid="$1" attempts="$2"
    while kill -0 "$pid" 2>/dev/null; do
        if (( attempts == 0 )); then return 1; fi
        attempts=$((attempts - 1))
        sleep 0.2
    done
}

stop_pi() {
    local requested="$1" actual="" pid="" args="" attempt
    [[ -f "$PI_STATE/session" && -f "$PI_STATE/pid" ]] || return 0
    read -r actual < "$PI_STATE/session"
    [[ "$actual" == "$requested" ]] || return 0
    read -r pid < "$PI_STATE/pid"
    [[ "$pid" =~ ^[0-9]+$ ]] || return 0
    args="$(ps -p "$pid" -o args= 2>/dev/null || true)"
    # Do not kill an unrelated process in case a PID was reused.
    if [[ "$args" == *"start.sh --pi"* ]] && kill -TERM "$pid" 2>/dev/null; then
        # Keep the SSH connection open while the remote launcher drains delivery.
        for ((attempt = 0; attempt < 120; attempt++)); do
            if ! read -r actual 2>/dev/null < "$PI_STATE/session" || [[ "$actual" != "$requested" ]] ||
                    ! kill -0 "$pid" 2>/dev/null; then
                return 0
            fi
            sleep 0.2
        done
    fi
}

mono_now() {
    # Seconds since boot: unaffected by NTP steps on a Pi without an RTC.
    local up=""
    if [[ -r /proc/uptime ]] && read -r up _ < /proc/uptime 2>/dev/null; then
        printf '%s\n' "${up%%.*}"
    else
        printf '%s\n' "$SECONDS"
    fi
}

json_or_null() { [[ -n "${1:-}" ]] && printf '%s' "$1" || printf 'null'; }

write_supervisor_status() {
    # Runtime state of the SDR supervisor for /api/diagnostics; replaced atomically.
    local state="$1" delay="${2:-}" tmp="$SUPERVISOR_STATUS.tmp"
    printf '{"schema_version":"1.0","mode":"%s","state":"%s","launcher_pid":%d,"sdr_pid":%s,"restarts_total":%d,"consecutive_failures":%d,"last_exit_code":%s,"last_run_seconds":%s,"restart_delay_seconds":%s,"updated_at_unix":%d}\n' \
        "$SUPERVISOR_MODE" "$state" "$$" "$(json_or_null "${SDR_PID:-}")" "$RESTARTS" "$CONSECUTIVE" \
        "$(json_or_null "${LAST_RC:-}")" "$(json_or_null "${LAST_RUN:-}")" "$(json_or_null "$delay")" \
        "$(date +%s)" > "$tmp" 2>/dev/null && mv -f "$tmp" "$SUPERVISOR_STATUS" 2>/dev/null || true
}

record_restart() {
    # Persistent, size-capped history of receiver exits (survives reboots).
    local delay="$1" ledger="$STATE_DIR/receiver-restarts.jsonl" boot="" size=0
    mkdir -p "$STATE_DIR" 2>/dev/null || return 0
    [[ ! -r /proc/sys/kernel/random/boot_id ]] || read -r boot < /proc/sys/kernel/random/boot_id || true
    [[ ! -f "$ledger" ]] || size="$(wc -c < "$ledger" | tr -d ' ')"
    if (( size > 262144 )); then mv -f "$ledger" "$ledger.1" 2>/dev/null || true; fi
    printf '{"at_unix":%d,"uptime_seconds":%d,"boot_id":"%s","commit":"%s","exit_code":%d,"run_seconds":%d,"consecutive_failures":%d,"restart_delay_seconds":%d}\n' \
        "$(date +%s)" "$(mono_now)" "$boot" "${NETRADAR_BUILD_COMMIT:-unknown}" "$LAST_RC" "$LAST_RUN" \
        "$CONSECUTIVE" "$delay" >> "$ledger" 2>/dev/null || true
}

reap_group() {
    # The pipeline leads its own process group (setsid); never leave rtl_sdr behind.
    local pgid="$1" attempt
    kill -0 -- "-$pgid" 2>/dev/null || return 0
    kill -TERM -- "-$pgid" 2>/dev/null || true
    for ((attempt = 0; attempt < 25; attempt++)); do
        kill -0 -- "-$pgid" 2>/dev/null || return 0
        sleep 0.2
    done
    kill -KILL -- "-$pgid" 2>/dev/null || true
}

sdr_owners() {
    # Processes already holding (or about to hold) the dongle, ours or anyone else's.
    pgrep -x rtl_sdr 2>/dev/null | tr '\n' ' ' | sed 's/ $//' || true
}

start_sdr() {
    local owners
    owners="$(sdr_owners)"
    if [[ -n "$owners" ]]; then
        info "RTL-SDR başka bir süreçte (PID $owners); ikinci bir alıcı başlatılmadı."
        return 1
    fi
    info "1090 MHz RTL-SDR alıcısı başlatılıyor..."
    # Isolate the subprocess group so rtl_sdr also stops at shutdown. 9>&-: children
    # must not inherit the ownership lock, or an orphan could hold it after a crash.
    setsid .venv/bin/python -m netradar.pipeline --rtl-sdr \
        --gain-db "${NETRADAR_GAIN_DB:-35}" --backend-url "$BACKEND" --diagnostics 9>&- &
    SDR_PID=$!
    SDR_STARTED="$(mono_now)"
    write_supervisor_status running
}

schedule_restart() {
    # Bounded exponential backoff; a run longer than HEALTHY_RUN resets it.
    local delay="$RESTART_BASE" i
    if (( LAST_RUN >= HEALTHY_RUN )); then CONSECUTIVE=0; fi
    CONSECUTIVE=$((CONSECUTIVE + 1))
    RESTARTS=$((RESTARTS + 1))
    for ((i = 1; i < CONSECUTIVE && delay < RESTART_MAX; i++)); do delay=$((delay * 2)); done
    if (( delay > RESTART_MAX )); then delay=$RESTART_MAX; fi
    RESTART_IN=$delay
    record_restart "$delay"
    write_supervisor_status backoff "$delay"
    info "SDR pipeline kapandı (çıkış kodu $LAST_RC, ${LAST_RUN} s çalıştı); ${delay} s sonra yeniden başlatılacak (ardışık hata: $CONSECUTIVE, toplam: $RESTARTS)."
}

cleanup_pi() {
    trap - EXIT INT TERM HUP
    info "Pi servisleri kapatılıyor..."
    [[ -z "${SUPERVISOR_STATUS:-}" ]] || write_supervisor_status stopping
    if [[ -n "${SDR_PID:-}" ]]; then
        kill -INT -- "-$SDR_PID" 2>/dev/null || kill -TERM "$SDR_PID" 2>/dev/null || true
        # Leave the API available through RTL cleanup and the producer's 10-second drain.
        if ! wait_for_exit "$SDR_PID" 100; then
            kill -TERM -- "-$SDR_PID" 2>/dev/null || true
            if ! wait_for_exit "$SDR_PID" 10; then
                kill -KILL -- "-$SDR_PID" 2>/dev/null || true
            fi
        fi
        wait "$SDR_PID" 2>/dev/null || true
        # rtl_sdr can outlive its pipeline (stuck USB transfer); without systemd's cgroup
        # kill (--pi over SSH) it would keep the dongle, so reap the whole group.
        reap_group "$SDR_PID"
    fi
    if [[ -n "${API_PID:-}" ]]; then
        kill -TERM "$API_PID" 2>/dev/null || true
        wait "$API_PID" 2>/dev/null || true
    fi
    if [[ -f "$PI_STATE/session" ]]; then
        local current=""
        read -r current < "$PI_STATE/session"
        [[ "$current" != "$NETRADAR_SESSION_ID" ]] || rm -rf "$PI_STATE"
    fi
}

legacy_owner() {
    # A live launcher recorded in the metadata that predates the flock lock. A PID
    # reused by an unrelated process does not match and is never signalled.
    local pid="" args=""
    [[ ! -r "$PI_STATE/pid" ]] || read -r pid < "$PI_STATE/pid" || true
    [[ "$pid" =~ ^[0-9]+$ && "$pid" != "$$" ]] || return 1
    args="$(ps -p "$pid" -o args= 2>/dev/null || true)"
    if [[ "$args" == *"start.sh --pi"* || "$args" == *"start.sh --service"* ]]; then
        printf '%s\n' "$pid"
        return 0
    fi
    return 1
}

acquire_receiver_lock() {
    local pid="" stale
    mkdir -p "$RUNTIME"
    # Atomic and race-free; the kernel releases it however this launcher exits.
    exec 9>>"$LOCK_FILE"
    if ! flock -n 9; then
        [[ ! -r "$PI_STATE/pid" ]] || read -r pid < "$PI_STATE/pid" || true
        die "Pi üzerinde NetRadar zaten çalışıyor (alıcı kilidi başka bir başlatıcıda${pid:+, kayıtlı PID $pid})."
    fi
    if pid="$(legacy_owner)"; then
        die "Kilit öncesi sürümden bir NetRadar başlatıcısı çalışıyor (PID $pid); önce onu durdurun."
    fi
    if [[ -e "$PI_STATE" ]]; then
        # We hold the lock, so no cooperating launcher owns this metadata any more.
        stale="$RUNTIME/pi.stale.$(date +%s).$$"
        mv "$PI_STATE" "$stale"
        info "Sahipsiz eski oturum bilgisi kenara alındı: ${stale#"$ROOT"/} (hiçbir süreç sonlandırılmadı)."
        # Keep the five newest stale records (pi.stale.<epoch>[.<pid>]) for diagnosis.
        local stales=() i
        while IFS= read -r stale; do
            stales+=("$stale")
        done < <(cd "$RUNTIME" && ls -1d pi.stale.* 2>/dev/null | sort -t. -k3,3n)
        for ((i = 0; i + 5 < ${#stales[@]}; i++)); do rm -rf "${RUNTIME:?}/${stales[i]}"; done
    fi
    mkdir "$PI_STATE"
}

run_pi() {
    [[ "$(uname -s)" == "Linux" ]] || die "--pi modu Linux/Raspberry Pi içindir."
    [[ "${NETRADAR_SESSION_ID:-}" =~ ^[0-9a-f]{32}$ ]] || die "Geçersiz başlatma oturumu."
    need rtl_sdr "Pi üzerinde: sudo apt install rtl-sdr"
    need curl "Pi üzerinde: sudo apt install curl"
    need setsid "util-linux paketi gerekli."
    need flock "util-linux paketi gerekli."
    acquire_receiver_lock
    printf '%s\n' "$$" > "$PI_STATE/pid"
    printf '%s\n' "$NETRADAR_SESSION_ID" > "$PI_STATE/session"
    SUPERVISOR_MODE="${1:-pi}"
    SUPERVISOR_STATUS="$RUNTIME/supervisor.json"
    STATE_DIR="${NETRADAR_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/netradar}"
    RESTART_BASE="${NETRADAR_RESTART_BASE_SECONDS:-5}"
    RESTART_MAX="${NETRADAR_RESTART_MAX_SECONDS:-300}"
    HEALTHY_RUN="${NETRADAR_HEALTHY_RUN_SECONDS:-300}"
    RESTARTS=0 CONSECUTIVE=0 RESTART_IN="" SDR_PID="" LAST_RC="" LAST_RUN=""
    rm -f "$SUPERVISOR_STATUS"
    trap cleanup_pi EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM HUP

    if [[ ! -x .venv/bin/python ]]; then
        need python3 "Python 3.10+ kur."
        python3 -m venv .venv
    fi
    if ! .venv/bin/python -c 'import fastapi, uvicorn, numpy, httpx' >/dev/null 2>&1; then
        info "Python bağımlılıkları kuruluyor..."
        .venv/bin/python -m pip install -r requirements-dev.txt
    fi
    curl --fail --silent "$BACKEND/healthz" >/dev/null 2>&1 &&
        die "8000 portunda bir backend zaten çalışıyor."
    # Running revision, reported by /api/diagnostics and /metrics.
    NETRADAR_BUILD_COMMIT="$(git -C "$ROOT" rev-parse HEAD 2>/dev/null || echo unknown)"
    NETRADAR_BUILD_REF="$(git -C "$ROOT" symbolic-ref --quiet --short HEAD 2>/dev/null || echo detached)"
    NETRADAR_BUILD_DIRTY=0
    [[ -z "$(git -C "$ROOT" status --porcelain --untracked-files=no 2>/dev/null || true)" ]] ||
        NETRADAR_BUILD_DIRTY=1
    export NETRADAR_BUILD_COMMIT NETRADAR_BUILD_REF NETRADAR_BUILD_DIRTY
    export NETRADAR_SUPERVISOR_STATUS="$SUPERVISOR_STATUS"
    info "FastAPI başlatılıyor (Pi localhost; erişim SSH tüneliyle)..."
    NETRADAR_EXPECT_RECEIVER=1 .venv/bin/python -m uvicorn netradar.backend.server:app \
        --host 127.0.0.1 --port 8000 --workers 1 --no-proxy-headers 9>&- &
    API_PID=$!
    local attempt
    for attempt in $(seq 1 50); do
        ready "$BACKEND/healthz" && break
        kill -0 "$API_PID" 2>/dev/null || die "Backend başlayamadı."
        sleep 0.3
    done
    ready "$BACKEND/healthz" || die "Backend sağlık kontrolü başarısız."
    if ! start_sdr; then
        [[ "$SUPERVISOR_MODE" == "service" ]] || die "RTL-SDR meşgul; alıcı başlatılamadı."
        LAST_RC=75 LAST_RUN=0 SDR_STARTED="$(mono_now)"
        schedule_restart
    fi
    # Service mode supervises the SDR pipeline itself: FastAPI stays up (so the
    # failure stays visible in /api/diagnostics) and only the pipeline restarts,
    # with bounded backoff. systemd restarts the whole unit if FastAPI dies.
    while :; do
        kill -0 "$API_PID" 2>/dev/null || die "Backend beklenmedik şekilde kapandı."
        if [[ -n "$SDR_PID" ]] && ! kill -0 "$SDR_PID" 2>/dev/null; then
            LAST_RC=0
            wait "$SDR_PID" 2>/dev/null || LAST_RC=$?
            LAST_RUN=$(( $(mono_now) - SDR_STARTED ))
            reap_group "$SDR_PID"
            SDR_PID=""
            if [[ "$SUPERVISOR_MODE" == "service" ]]; then
                schedule_restart
            else
                write_supervisor_status stopped
                info "SDR pipeline kapandı. Backend tanılama için açık kalacak."
            fi
        fi
        if [[ -z "$SDR_PID" && -n "$RESTART_IN" ]]; then
            if (( RESTART_IN <= 0 )); then
                RESTART_IN=""
                if ! start_sdr; then
                    LAST_RC=75 LAST_RUN=0
                    schedule_restart
                fi
            else
                RESTART_IN=$((RESTART_IN - 1))
            fi
        fi
        # Transient children inherit fd 9 too; the long-lived ones must not hold the lock.
        sleep 1 9>&-
    done
}

cleanup_mac() {
    trap - EXIT INT TERM
    if [[ -n "${WEB_PID:-}" ]]; then
        kill -TERM "$WEB_PID" 2>/dev/null || true
        wait "$WEB_PID" 2>/dev/null || true
    fi
    if [[ -n "${SSH_SOCKET:-}" && -n "${TARGET:-}" && -n "${REMOTE_STOP:-}" ]]; then
        ssh -S "$SSH_SOCKET" -o ControlMaster=auto -o BatchMode=yes -T "$TARGET" \
            "$REMOTE_STOP" </dev/null >/dev/null 2>&1 || true
    fi
    if [[ -n "${REMOTE_PID:-}" ]]; then
        kill -TERM "$REMOTE_PID" 2>/dev/null || true
        wait "$REMOTE_PID" 2>/dev/null || true
    fi
    if [[ -n "${SSH_SOCKET:-}" && -n "${TARGET:-}" ]]; then
        ssh -S "$SSH_SOCKET" -O exit "$TARGET" >/dev/null 2>&1 || true
    fi
    [[ -z "${SSH_TMP:-}" ]] || rm -rf "$SSH_TMP"
    info "Kapatıldı."
}

install_frontend() {
    need npm "Node.js 22.12+ veya 24+ kur."
    need node "Node.js 22.12+ veya 24+ kur."
    local version
    version="$(node -p 'const [a,b]=process.versions.node.split(".").map(Number); (a===22&&b>=12)||a>=24 ? "ok":"bad"')"
    [[ "$version" == "ok" ]] || die "Node.js 22.12+ veya 24+ gerekli."
    if [[ ! -x frontend/node_modules/.bin/vite ||
          frontend/package-lock.json -nt frontend/node_modules/.package-lock.json ]]; then
        info "Frontend bağımlılıkları hazırlanıyor (npm ci)..."
        (cd frontend && npm ci)
    fi
}

update_mac_checkout() {
    # Fast-forward the Mac copy to GitHub main before launching, but only when it
    # is safe: on main, no local edits, not diverged. Never touches other branches.
    [[ -z "${NETRADAR_NO_SELF_UPDATE:-}" ]] || return 0
    command -v git >/dev/null 2>&1 && [[ -e "$ROOT/.git" ]] || return 0
    local branch
    branch="$(git symbolic-ref --quiet --short HEAD 2>/dev/null || true)"
    [[ "$branch" == "main" ]] || return 0
    if ! git fetch --quiet origin main 2>/dev/null; then
        info "GitHub'a ulaşılamadı; güncelleme kontrolü atlandı."
        return 0
    fi
    [[ "$(git rev-parse HEAD)" != "$(git rev-parse origin/main)" ]] || return 0
    if ! git merge-base --is-ancestor HEAD origin/main; then
        info "Yerel main GitHub'dan ayrışmış; otomatik güncelleme atlandı."
        return 0
    fi
    if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
        info "Yerel değişiklik var; otomatik güncelleme atlandı (git pull --ff-only ile elle güncelle)."
        return 0
    fi
    info "GitHub'da yeni sürüm var; Mac kopyası güncelleniyor..."
    git merge --ff-only --quiet origin/main
    exec env NETRADAR_NO_SELF_UPDATE=1 bash "$ROOT/start.sh"
}

run_mac() {
    need curl "curl gerekli."
    [[ "$(uname -s)" == "Darwin" ]] ||
        die "Varsayılan başlatma Mac içindir. Pi yalnızca --pi ile başlatılır."
    update_mac_checkout
    install_frontend
    mkdir -p "$RUNTIME"
    TARGET="${NETRADAR_PI_TARGET:-netradar@netradar.local}"
    trap cleanup_mac EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    need ssh "Pi için SSH gerekli."
    need python3 "Oturum kimliği oluşturmak için Python 3 gerekli."
    SSH_TMP="$(mktemp -d /tmp/netradar.XXXXXX)"
    SSH_SOCKET="$SSH_TMP/ssh.sock"
    local session directory quoted_dir remote_start
    session="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
    directory="${NETRADAR_PI_DIR:-netradar}"
    [[ -n "$directory" && "$directory" != "." && "$directory" != ".." ]] ||
        die "NETRADAR_PI_DIR geçersiz."
    printf -v quoted_dir '%q' "$directory"
    [[ "$directory" == /* ]] || quoted_dir="\$HOME/$quoted_dir"
    info "Pi SSH tüneli: $TARGET (gerekirse bir defa şifre sorulur)."
    ssh -M -S "$SSH_SOCKET" -o ControlMaster=yes -o ControlPersist=no \
        -o ExitOnForwardFailure=yes -o ConnectTimeout=12 -f -N \
        -L 127.0.0.1:8000:127.0.0.1:8000 "$TARGET" ||
        die "Pi'ye SSH bağlantısı kurulamadı."
    local i
    # If the always-on service (scripts/pi_install_service.sh) runs on the Pi, just
    # attach to it: it updates itself from GitHub and keeps running after Ctrl+C.
    if ssh -S "$SSH_SOCKET" -o ControlMaster=auto -o BatchMode=yes -T "$TARGET" \
        'XDG_RUNTIME_DIR=/run/user/$(id -u) systemctl --user is-enabled --quiet netradar.service' \
        </dev/null >/dev/null 2>&1; then
        ATTACHED=1
        info "Pi'de NetRadar servisi kurulu; ona bağlanılıyor (güncelleme kanalı ve ayarlar Pi'deki ~/.config/netradar.env)."
        [[ -z "${NETRADAR_GAIN_DB:-}" ]] ||
            info "Not: servis modunda gain Pi'deki ~/.config/netradar.env dosyasından okunur."
        for i in $(seq 1 180); do
            ready "$BACKEND/healthz" && break
            sleep 1
        done
        ready "$BACKEND/healthz" ||
            die "Pi servisi yanıt vermiyor; Pi'de: journalctl --user -u netradar -n 50"
    else
        remote_start="if [ ! -d $quoted_dir/.git ]; then git clone https://github.com/adenizli/netradar.git $quoted_dir || exit 1; fi; git -C $quoted_dir pull --ff-only && cd $quoted_dir && exec env NETRADAR_SESSION_ID=$session NETRADAR_GAIN_DB=${NETRADAR_GAIN_DB:-35} bash start.sh --pi"
        REMOTE_STOP="cd $quoted_dir && bash start.sh --stop-pi $session"
        info "Pi'de backend ve RTL-SDR başlatılıyor..."
        ssh -S "$SSH_SOCKET" -o ControlMaster=auto -o BatchMode=yes \
            -T "$TARGET" "$remote_start" &
        REMOTE_PID=$!
        for i in $(seq 1 180); do
            ready "$BACKEND/healthz" && break
            kill -0 "$REMOTE_PID" 2>/dev/null || die "Pi başlatılamadı; loglara bak."
            sleep 1
        done
        ready "$BACKEND/healthz" || die "Backend hazır değil; Pi loglarını kontrol et."
    fi
    info "Radar arayüzü başlatılıyor..."
    (cd frontend; export VITE_BACKEND_URL="$BACKEND"; \
        export VITE_LAUNCHER=1; \
        exec ./node_modules/.bin/vite --host 127.0.0.1 --port 5173 --strictPort) &
    WEB_PID=$!
    for i in $(seq 1 45); do
        ready "$RADAR" && break
        kill -0 "$WEB_PID" 2>/dev/null || die "Frontend açılamadı."
        sleep 0.3
    done
    ready "$RADAR" || die "Radar arayüzü hazır değil."
    info "RADAR HAZIR: $RADAR (Ctrl+C ile tüm süreçleri kapat)"
    open "$RADAR" >/dev/null 2>&1 || true
    while :; do
        kill -0 "$WEB_PID" 2>/dev/null || die "Frontend kapandı."
        if [[ -n "${ATTACHED:-}" ]]; then
            ssh -S "$SSH_SOCKET" -O check "$TARGET" >/dev/null 2>&1 ||
                die "Pi SSH tüneli koptu (Pi servisi çalışmaya devam ediyor)."
        else
            kill -0 "$REMOTE_PID" 2>/dev/null || die "Pi bağlantısı/alıcı kapandı."
        fi
        sleep 1
    done
}

show_events() {
    # Print the Pi's power/shutdown/internet event report (netradar-monitor.service).
    need ssh "Pi için SSH gerekli."
    local target directory quoted_dir
    target="${NETRADAR_PI_TARGET:-netradar@netradar.local}"
    directory="${NETRADAR_PI_DIR:-netradar}"
    printf -v quoted_dir '%q' "$directory"
    [[ "$directory" == /* ]] || quoted_dir="\$HOME/$quoted_dir"
    ssh -o ConnectTimeout=12 -T "$target" \
        "cd $quoted_dir && python3 tools/station_monitor.py --report --days ${NETRADAR_EVENT_DAYS:-30}" ||
        die "Pi'den olay raporu alınamadı."
}

case "${1:-}" in
    --pi) run_pi ;;
    --events) show_events ;;
    --service)
        # Started by the netradar.service systemd unit on the Pi.
        NETRADAR_SESSION_ID="$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
        export NETRADAR_SESSION_ID
        run_pi service
        ;;
    --stop-pi) [[ -n "${2:-}" ]] && stop_pi "$2" ;;
    --help|-h)
        cat <<'HELP'
NetRadar tek komut (Mac -> Raspberry Pi + frontend)
  ./start.sh          Canlı RTL-SDR + backend + radar arayüzü
  ./start.sh --events Pi'nin olay raporu: elektrik kesintisi, kapatma, internet
Değişkenler: NETRADAR_PI_TARGET, NETRADAR_PI_DIR, NETRADAR_GAIN_DB, NETRADAR_EVENT_DAYS
Kapat: Ctrl+C
Pi'de sürekli çalışma, otomatik güncelleme ve olay kaydı (Pi'de bir kez):
  bash scripts/pi_install_service.sh
HELP
        ;;
    "") run_mac ;;
    *) die "Bilinmeyen argüman: $1 (./start.sh --help)" ;;
esac
