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
# 4. If requirements*.txt changed, build the candidate's dependencies in a separate
#    virtualenv (.netradar-run/venv-candidate) and validate with it; the running
#    receiver's .venv is never modified. Activation swaps the directories and keeps
#    the previous environment as .netradar-run/venv-previous for rollback.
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
CANDIDATE_VENV="$STATE_DIR/venv-candidate"
PREVIOUS_VENV="$STATE_DIR/venv-previous"
# Written before the live checkout changes, removed when the attempt is recorded. If the
# updater is killed in between (timeout, power cut), the next run finishes the job.
PENDING="$STATE_DIR/deploy-pending"
RETRY_FILE="$STATE_DIR/retry-after"
RETRY_SECONDS="${NETRADAR_RETRY_SECONDS:-1800}"
old="" new="" venv_swapped=0 was_ready=0 was_backend=0 requirements_changed=0

[[ "${NETRADAR_AUTO_UPDATE:-1}" != "0" ]] || exit 0
mkdir -p "$STATE_DIR"
# One update at a time (timer, manual run, bootstrap): never race two deployments.
exec 8>>"$STATE_DIR/update.lock"
if ! flock -n 8; then
    log "Başka bir güncelleme çalışıyor; bu deneme atlandı."
    exit 0
fi

if [[ -f "$PENDING" ]]; then
    recover_pending
fi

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
if [[ -f "$RETRY_FILE" ]]; then
    read -r retry_commit retry_at < "$RETRY_FILE" || true
    if [[ "$retry_commit" == "$new" && "${retry_at:-0}" =~ ^[0-9]+$ ]] && (( $(date +%s) < retry_at )); then
        exit 0   # A transient validation error (network, disk); retry later, not every 2 min.
    fi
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

# Keep this revision's readiness tool: a rollback may return to code without it. A
# revision that predates the tool is probed with the candidate's own tool, so "was it
# ready before?" means the same as "is it ready after?".
if [[ -f "$ROOT/tools/receiver_ready.py" ]]; then
    cp "$ROOT/tools/receiver_ready.py" "$READY_TOOL"
elif git cat-file -e "$new:tools/receiver_ready.py" 2>/dev/null; then
    git show "$new:tools/receiver_ready.py" > "$READY_TOOL"
fi

# Whatever runs now, which can be older than HEAD after a docs-only update.
was_ready=0 was_backend=0
receiver_ready "" 0 3 && was_ready=1
backend_ready "" 0 && was_backend=1

log "Doğrulanıyor: ${old:0:7} -> ${new:0:7}"
if ! validate_candidate "$new"; then
    remove_candidate
    rm -rf "$CANDIDATE_VENV"
    if (( VALIDATION_TRANSIENT )); then
        printf '%s %s\n' "$new" "$(( $(date +%s) + RETRY_SECONDS ))" > "$RETRY_FILE"
        record "validation_error" "$VALIDATION_ERROR"
        log "HATA: ${new:0:7} doğrulanamadı ($VALIDATION_ERROR); geçici kabul edildi, ${RETRY_SECONDS}s sonra yeniden denenecek."
        exit 1
    fi
    printf '%s\n' "$new" > "$BAD_COMMIT_FILE"
    record "validation_failed" "$VALIDATION_ERROR"
    log "HATA: ${new:0:7} doğrulamadan geçmedi ($VALIDATION_ERROR); canlı kopyaya dokunulmadı."
    exit 1
fi
remove_candidate
rm -f "$RETRY_FILE"

log "Güncelleniyor: ${old:0:7} -> ${new:0:7}"
write_pending
git merge --ff-only --quiet "$new"
# The new revision defines its own readiness; use its tool from here on.
if [[ -f "$ROOT/tools/receiver_ready.py" ]]; then
    cp "$ROOT/tools/receiver_ready.py" "$READY_TOOL"
fi
if (( requirements_changed )); then
    activate_candidate_venv
    write_pending
fi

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

write_pending() {
    printf '%s %s %s %s %s %s\n' "$old" "$new" "$venv_swapped" "$was_ready" "$was_backend" \
        "$requirements_changed" > "$PENDING.tmp" && mv -f "$PENDING.tmp" "$PENDING"
}

recover_pending() {
    # A previous run was interrupted after it started changing the live checkout.
    local head
    read -r old new venv_swapped was_ready was_backend requirements_changed < "$PENDING" || true
    head="$(git rev-parse HEAD)"
    if [[ "$head" == "$old" && "$venv_swapped" != 1 ]]; then
        log "Önceki güncelleme birleştirmeden önce kesilmiş (${new:0:7}); canlı kopya değişmedi."
        record "interrupted_before_activation" ""
        return 0
    fi
    if [[ "$head" != "$new" ]]; then
        log "HATA: yarım kalmış güncelleme kaydı (${old:0:7} -> ${new:0:7}) HEAD ${head:0:7} ile uyuşmuyor; elle kontrol edin: $PENDING"
        exit 1
    fi
    log "Önceki güncelleme yarıda kesilmiş (${old:0:7} -> ${new:0:7}); hazır olma kontrolü tamamlanıyor."
    if service_wanted; then
        svc restart "$SERVICE" || true
    fi
    if receiver_ready "$new" "$HEALTH_TIMEOUT" "$HEALTH_SETTLE"; then
        rm -f "$BAD_COMMIT_FILE"
        record "deployed_after_interruption" ""
        log "Güncelleme tamam: ${new:0:7} çalışıyor ve alıcı hazır."
        exit 0
    fi
    if (( was_ready )) || { (( was_backend )) && ! backend_ready "$new" 10; }; then
        rollback "yarım kalan güncellemede alıcı hazır olmadı: $READY_PROBLEMS"
    fi
    record "deployed_receiver_not_ready" "$READY_PROBLEMS"
    exit 0
}

record() {
    # Append one deployment attempt to the persistent history (best effort, capped). Every
    # attempt ends here, so this also clears the in-progress marker.
    local result="$1" reason="$2" history="$HISTORY_DIR/deployments.jsonl" size=0
    rm -f "$PENDING"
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

bounded() {
    # Lowest CPU priority, and a time limit where coreutils timeout(1) exists.
    if command -v timeout >/dev/null 2>&1; then
        timeout "${NETRADAR_PIP_TIMEOUT:-1200}" nice -n 19 "$@"
    else
        nice -n 19 "$@"
    fi
}

build_candidate_venv() {
    # A fresh virtualenv from the same base interpreter, with the candidate's requirements.
    rm -rf "$CANDIDATE_VENV"
    log "requirements değişti; aday bağımlılıklar ayrı bir ortamda kuruluyor..."
    bounded "$ROOT/.venv/bin/python" -m venv "$CANDIDATE_VENV" || return 1
    (cd "$CANDIDATE" && bounded "$CANDIDATE_VENV/bin/python" -m pip install --quiet -r requirements-dev.txt)
}

activate_candidate_venv() {
    # Same file system, so both renames are atomic. Scripts call `.venv/bin/python -m`,
    # which works from the new location; entry-point shebangs in the venv are not used.
    rm -rf "$PREVIOUS_VENV"
    mv "$ROOT/.venv" "$PREVIOUS_VENV"
    mv "$CANDIDATE_VENV" "$ROOT/.venv"
    venv_swapped=1
    log "Yeni Python ortamı etkin; önceki ortam .netradar-run/venv-previous içinde."
}

restore_previous_venv() {
    [[ "$venv_swapped" == 1 && -d "$PREVIOUS_VENV" ]] || return 0
    rm -rf "$STATE_DIR/venv-failed"
    mv "$ROOT/.venv" "$STATE_DIR/venv-failed"
    mv "$PREVIOUS_VENV" "$ROOT/.venv"
    rm -rf "$STATE_DIR/venv-failed"
    venv_swapped=0
    log "Önceki Python ortamı geri yüklendi."
}

remove_candidate() {
    git worktree remove --force "$CANDIDATE" >/dev/null 2>&1 || rm -rf "$CANDIDATE"
    git worktree prune >/dev/null 2>&1 || true
}

validate_candidate() {
    # Check the new revision in its own worktree, without touching the live checkout or
    # the live virtualenv. Every step is mandatory: a missing tool fails validation.
    local commit="$1" python="$ROOT/.venv/bin/python" script replay
    VALIDATION_ERROR="" VALIDATION_TRANSIENT=0
    remove_candidate
    if ! git worktree add --quiet --detach --force "$CANDIDATE" "$commit" >/dev/null 2>&1; then
        VALIDATION_ERROR="git worktree oluşturulamadı" VALIDATION_TRANSIENT=1
        return 1
    fi
    for script in "$CANDIDATE"/start.sh "$CANDIDATE"/scripts/*.sh; do
        [[ -f "$script" ]] || continue
        bash -n "$script" 2>/dev/null || { VALIDATION_ERROR="bash sözdizimi: ${script#"$CANDIDATE"/}"; return 1; }
    done
    if [[ ! -x "$python" ]]; then
        VALIDATION_ERROR=".venv yok; doğrulama yapılamadı" VALIDATION_TRANSIENT=1
        return 1
    fi
    if (( requirements_changed )); then
        # Network or disk trouble is not proof that the commit is bad: retry later.
        build_candidate_venv ||
            { VALIDATION_ERROR="aday bağımlılık kurulumu başarısız" VALIDATION_TRANSIENT=1; return 1; }
        python="$CANDIDATE_VENV/bin/python"
    fi
    (cd "$CANDIDATE" && nice -n 19 "$python" -m compileall -q netradar tools >/dev/null 2>&1) ||
        { VALIDATION_ERROR="Python derleme hatası"; return 1; }
    (cd "$CANDIDATE" && nice -n 19 "$python" tools/verify_fixtures.py >/dev/null 2>&1) ||
        { VALIDATION_ERROR="fixture doğrulaması başarısız"; return 1; }
    replay="$CANDIDATE/fixtures/synthetic_adsb_2msps.cu8"
    [[ -f "$replay" ]] || { VALIDATION_ERROR="sentetik IQ fixture'ı yok"; return 1; }
    (cd "$CANDIDATE" && nice -n 19 "$python" -m netradar.pipeline --iq "$replay" >/dev/null 2>&1) ||
        { VALIDATION_ERROR="sentetik IQ pipeline testi başarısız"; return 1; }
    return 0
}

rollback() {
    local reason="$1"
    log "HATA: $reason. ${old:0:7} sürümüne geri dönülüyor."
    git reset --quiet --keep "$old"
    restore_previous_venv
    printf '%s\n' "$new" > "$BAD_COMMIT_FILE"
    record "rolled_back" "$reason"
    if service_wanted; then
        svc restart "$SERVICE" || true
        # No commit requirement: the previous revision may predate build identity.
        receiver_ready "" "$HEALTH_TIMEOUT" "$HEALTH_SETTLE" ||
            backend_ready "" 10 ||
            log "Eski sürüm de sağlıklı açılmadı; alıcıyı kontrol et."
    fi
    exit 1
}

main "$@"; exit $?
