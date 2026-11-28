#!/usr/bin/env bash
# NetRadar Pi auto-update: run periodically by netradar-update.timer (systemd user unit).
#
# Production policy (docs/OPERATIONS.md):
# 1. Follow a deployment channel, by default the "stable" branch, which only moves when
#    someone promotes a reviewed main commit (scripts/promote_stable.sh). Following
#    "main" directly is an explicit opt-in: NETRADAR_UPDATE_BRANCH=main in
#    ~/.config/netradar.env. NETRADAR_AUTO_UPDATE=0 disables automatic updates.
# 2. Update only with a fast-forward on a clean checkout of the channel branch;
#    never delete or overwrite local changes on the Pi.
# 3. Validate the candidate in a separate git worktree before touching the live
#    checkout: shell syntax, Python byte-compilation, fixture verification and a
#    synthetic IQ replay through the production pipeline (niced).
# 4. Install Python dependencies if requirements*.txt changed.
# 5. Restart netradar.service if runtime files changed, then require receiver
#    readiness (tools/receiver_ready.py): the new commit serves the API, the SDR
#    supervisor runs, IQ flows at the expected rate with zero application drops.
# 6. Roll back to the previous commit if the receiver (or at least the API) was
#    ready before and is not after, and mark the bad commit so it is not retried.
# Every attempt is appended to ~/.local/state/netradar/deployments.jsonl.
#
# The body is one function called on the last line, so bash parses the whole script
# up front and keeps running the version that started even if the file is edited in
# place (git itself replaces files with new inodes, which is already safe).
set -Eeuo pipefail

main() {
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

REMOTE="${NETRADAR_UPDATE_REMOTE:-origin}"
BRANCH="${NETRADAR_UPDATE_BRANCH:-stable}"
SERVICE="${NETRADAR_SERVICE:-netradar.service}"
HEALTH_URL="${NETRADAR_HEALTH_URL:-http://127.0.0.1:8000/healthz}"
DIAGNOSTICS_URL="${NETRADAR_DIAGNOSTICS_URL:-http://127.0.0.1:8000/api/diagnostics}"
HEALTH_TIMEOUT="${NETRADAR_HEALTH_TIMEOUT:-120}"
# Readiness must hold this long after it is first observed (catches SDR crashes).
HEALTH_SETTLE="${NETRADAR_HEALTH_SETTLE:-20}"
STATE_DIR="$ROOT/.netradar-run"
BAD_COMMIT_FILE="$STATE_DIR/bad-commit"
CANDIDATE="$STATE_DIR/candidate"
HISTORY_DIR="${NETRADAR_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/netradar}"
READY_TOOL="$STATE_DIR/receiver_ready.py"
old="" new=""

[[ "${NETRADAR_AUTO_UPDATE:-1}" != "0" ]] || exit 0
mkdir -p "$STATE_DIR"

current_branch="$(git symbolic-ref --quiet --short HEAD || true)"
if [[ "$current_branch" != "$BRANCH" ]]; then
    if [[ "$current_branch" == "main" && -z "${NETRADAR_UPDATE_BRANCH:-}" ]]; then
        log "Otomatik güncelleme artık '$BRANCH' kanalını izliyor; Pi 'main' üzerinde, güncelleme atlandı."
        log "Geçiş: bash scripts/pi_install_service.sh --channel $BRANCH  (main'i izlemek için ~/.config/netradar.env: NETRADAR_UPDATE_BRANCH=main)"
    else
        log "Pi '$current_branch' branch'inde, '$BRANCH' değil; güncelleme atlandı."
    fi
    exit 0
fi

if ! git fetch --quiet "$REMOTE" "$BRANCH" 2>/dev/null; then
    log "GitHub'a veya '$REMOTE/$BRANCH' kanalına ulaşılamadı; sonraki denemede tekrar bakılacak."
    exit 0
fi

old="$(git rev-parse HEAD)"
new="$(git rev-parse "refs/remotes/$REMOTE/$BRANCH")"
[[ "$old" != "$new" ]] || exit 0

if [[ -f "$BAD_COMMIT_FILE" && "$(cat "$BAD_COMMIT_FILE")" == "$new" ]]; then
    exit 0   # This commit already failed and was rolled back; wait for a newer one.
fi
if ! git merge-base --is-ancestor "$old" "$new"; then
    log "Yerel $BRANCH, $REMOTE/$BRANCH'den ayrışmış; güncelleme atlandı (elle çöz)."
    exit 0
fi
if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
    log "Pi'de commit edilmemiş değişiklik var; güncelleme atlandı (silinmez)."
    exit 0
fi

changed="$(git diff --name-only "$old" "$new")"
requirements_changed=0
if grep -q '^requirements' <<<"$changed"; then
    requirements_changed=1
fi

# Keep this revision's readiness tool: a rollback may return to code without it.
if [[ -f "$ROOT/tools/receiver_ready.py" ]]; then
    cp "$ROOT/tools/receiver_ready.py" "$READY_TOOL"
fi

# Whatever runs now, which can be older than HEAD after a docs-only update.
was_ready=0 was_backend=0
receiver_ready "" 0 3 && was_ready=1
backend_ready "" 0 && was_backend=1

log "Doğrulanıyor: ${old:0:7} -> ${new:0:7}"
if ! validate_candidate "$new"; then
    remove_candidate
    if (( requirements_changed )); then
        install_requirements "$ROOT" || log "Eski bağımlılıklar geri kurulamadı."
    fi
    printf '%s\n' "$new" > "$BAD_COMMIT_FILE"
    record "validation_failed" "$VALIDATION_ERROR"
    log "HATA: ${new:0:7} doğrulamadan geçmedi ($VALIDATION_ERROR); canlı kopyaya dokunulmadı."
    exit 1
fi
remove_candidate

log "Güncelleniyor: ${old:0:7} -> ${new:0:7}"
git merge --ff-only --quiet "$new"

if ! needs_restart <<<"$changed"; then
    log "Sadece doküman/frontend/test değişti; servis yeniden başlatılmadı."
    rm -f "$BAD_COMMIT_FILE"
    record "deployed_without_restart" ""
    exit 0
fi

if ! service_wanted; then
    log "$SERVICE elle durdurulmuş; kod güncellendi ama servis başlatılmadı."
    record "deployed_service_stopped" ""
    exit 0
fi

log "$SERVICE yeniden başlatılıyor..."
svc restart "$SERVICE" || true
if receiver_ready "$new" "$HEALTH_TIMEOUT" "$HEALTH_SETTLE"; then
    rm -f "$BAD_COMMIT_FILE"
    record "deployed" ""
    log "Güncelleme tamam: ${new:0:7} çalışıyor ve alıcı hazır."
    exit 0
fi

if (( was_ready )); then
    rollback "yeni sürümde alıcı ${HEALTH_TIMEOUT}s içinde hazır olmadı: $READY_PROBLEMS"
fi
if (( was_backend )) && ! backend_ready "$new" 10; then
    rollback "yeni sürümün API'si açılmadı: $READY_PROBLEMS"
fi
record "deployed_receiver_not_ready" "$READY_PROBLEMS"
log "UYARI: alıcı hazır değil; güncellemeden önce de değildi (dongle bağlı mı?)."
log "Güncelleme geri alınmadı: ${new:0:7} çalışmaya çalışıyor."
exit 0
}

log() { printf '[netradar-update] %s\n' "$*"; }

svc() { systemctl --user "$@"; }

json_string() {
    local text="${1//\\/\\\\}"
    text="${text//\"/\\\"}"
    printf '"%s"' "$(tr -d '\000-\037' <<<"$text")"
}

record() {
    # Append one deployment attempt to the persistent history (best effort, capped).
    local result="$1" reason="$2" history="$HISTORY_DIR/deployments.jsonl" size=0
    mkdir -p "$HISTORY_DIR" 2>/dev/null || return 0
    [[ ! -f "$history" ]] || size="$(wc -c < "$history" | tr -d ' ')"
    if (( size > 262144 )); then mv -f "$history" "$history.1" 2>/dev/null || true; fi
    printf '{"at_unix":%d,"channel":%s,"from":"%s","to":"%s","result":"%s","reason":%s}\n' \
        "$(date +%s)" "$(json_string "$BRANCH")" "$old" "$new" "$result" "$(json_string "$reason")" \
        >> "$history" 2>/dev/null || true
}

service_running() {
    local state
    state="$(svc is-active "$SERVICE" 2>/dev/null || true)"
    [[ "$state" == "active" ]]
}

service_wanted() {
    # Restart if it is enabled (incl. a crash loop) or currently running.
    # A service stopped by hand (disabled and inactive) is left stopped.
    svc is-enabled --quiet "$SERVICE" 2>/dev/null || service_running
}

healthz_now() {
    service_running && curl --fail --silent --max-time 3 "$HEALTH_URL" >/dev/null 2>&1
}

wait_healthz() {
    local timeout="$1" settle="$2" waited=0
    while (( waited < timeout )); do
        if healthz_now; then
            sleep "$settle"
            healthz_now && return 0
        fi
        sleep 1
        waited=$((waited + 1))
    done
    healthz_now
}

ready_command() {
    # Run the readiness check with the given extra arguments.
    if [[ -n "${NETRADAR_READY_COMMAND:-}" ]]; then
        # shellcheck disable=SC2086
        ${NETRADAR_READY_COMMAND} "$@"
    else
        python3 "$READY_TOOL" --url "$DIAGNOSTICS_URL" "$@"
    fi
}

have_ready_tool() { [[ -n "${NETRADAR_READY_COMMAND:-}" || -f "$READY_TOOL" ]]; }

receiver_ready() {
    # receiver_ready <commit|""> <timeout> <settle>: the receiver acquires RF without loss
    # (and runs <commit> when one is given).
    local commit="$1" timeout="$2" settle="$3" output expect=()
    [[ -z "$commit" ]] || expect=(--expect-commit "$commit")
    READY_PROBLEMS=""
    if ! have_ready_tool; then
        wait_healthz "$timeout" "$settle" && return 0
        READY_PROBLEMS="/healthz yanıt vermedi"
        return 1
    fi
    service_running || { READY_PROBLEMS="$SERVICE çalışmıyor"; return 1; }
    if output="$(ready_command --timeout "$timeout" --settle "$settle" ${expect[@]+"${expect[@]}"} 2>&1)"; then
        return 0
    fi
    READY_PROBLEMS="${output:-hazır değil}"
    return 1
}

backend_ready() {
    # backend_ready <commit|""> <timeout>: the API answers (from <commit> when given),
    # even if the receiver is down.
    local commit="$1" timeout="$2" output expect=()
    [[ -z "$commit" ]] || expect=(--expect-commit "$commit")
    READY_PROBLEMS=""
    if ! have_ready_tool; then
        wait_healthz "$timeout" 0 && return 0
        READY_PROBLEMS="/healthz yanıt vermedi"
        return 1
    fi
    service_running || { READY_PROBLEMS="$SERVICE çalışmıyor"; return 1; }
    if output="$(ready_command --backend-only --timeout "$timeout" --settle 0 ${expect[@]+"${expect[@]}"} 2>&1)"; then
        return 0
    fi
    READY_PROBLEMS="${output:-API hazır değil}"
    return 1
}

needs_restart() {
    # Runtime files on the Pi: anything except docs, the frontend (served from
    # the Mac by Vite), tests, fixtures, and Markdown files.
    local file
    while IFS= read -r file; do
        [[ -n "$file" ]] || continue
        case "$file" in
            docs/*|frontend/*|tests/*|fixtures/*|*.md) ;;
            *) return 0 ;;
        esac
    done
    return 1
}

install_requirements() {
    local tree="$1"
    if [[ ! -x "$ROOT/.venv/bin/python" ]]; then
        log ".venv yok; bağımlılıklar servis ilk açılışta kurulacak."
        return 0
    fi
    log "requirements değişti; Python bağımlılıkları kuruluyor..."
    (cd "$tree" && "$ROOT/.venv/bin/python" -m pip install --quiet -r requirements-dev.txt)
}

remove_candidate() {
    git worktree remove --force "$CANDIDATE" >/dev/null 2>&1 || rm -rf "$CANDIDATE"
    git worktree prune >/dev/null 2>&1 || true
}

validate_candidate() {
    # Check the new revision in its own worktree, without touching the live checkout.
    local commit="$1" python="$ROOT/.venv/bin/python" script replay
    VALIDATION_ERROR=""
    remove_candidate
    if ! git worktree add --quiet --detach --force "$CANDIDATE" "$commit" >/dev/null 2>&1; then
        VALIDATION_ERROR="git worktree oluşturulamadı"
        return 1
    fi
    for script in "$CANDIDATE"/start.sh "$CANDIDATE"/scripts/*.sh; do
        [[ -f "$script" ]] || continue
        bash -n "$script" 2>/dev/null || { VALIDATION_ERROR="bash sözdizimi: ${script#"$CANDIDATE"/}"; return 1; }
    done
    if (( requirements_changed )); then
        install_requirements "$CANDIDATE" || { VALIDATION_ERROR="bağımlılık kurulumu başarısız"; return 1; }
    fi
    if [[ ! -x "$python" ]]; then
        log ".venv yok; Python doğrulaması atlandı."
        return 0
    fi
    (cd "$CANDIDATE" && nice -n 19 "$python" -m compileall -q netradar tools >/dev/null 2>&1) ||
        { VALIDATION_ERROR="Python derleme hatası"; return 1; }
    if [[ -f "$CANDIDATE/tools/verify_fixtures.py" ]]; then
        (cd "$CANDIDATE" && nice -n 19 "$python" tools/verify_fixtures.py >/dev/null 2>&1) ||
            { VALIDATION_ERROR="fixture doğrulaması başarısız"; return 1; }
    fi
    replay="$CANDIDATE/fixtures/synthetic_adsb_2msps.cu8"
    if [[ -f "$replay" ]]; then
        (cd "$CANDIDATE" && nice -n 19 "$python" -m netradar.pipeline --iq "$replay" >/dev/null 2>&1) ||
            { VALIDATION_ERROR="sentetik IQ pipeline testi başarısız"; return 1; }
    fi
    return 0
}

rollback() {
    local reason="$1"
    log "HATA: $reason. ${old:0:7} sürümüne geri dönülüyor."
    git reset --quiet --keep "$old"
    if (( requirements_changed )); then
        install_requirements "$ROOT" || log "Eski bağımlılıklar geri kurulamadı."
    fi
    printf '%s\n' "$new" > "$BAD_COMMIT_FILE"
    record "rolled_back" "$reason"
    if service_wanted; then
        svc restart "$SERVICE" || true
        receiver_ready "$old" "$HEALTH_TIMEOUT" "$HEALTH_SETTLE" ||
            backend_ready "$old" 10 ||
            log "Eski sürüm de sağlıklı açılmadı; alıcıyı kontrol et."
    fi
    exit 1
}

main "$@"; exit $?
