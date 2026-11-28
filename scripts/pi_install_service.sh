#!/usr/bin/env bash
# Install (or remove) NetRadar on the Pi so it comes back by itself after a power cut:
#   - netradar.service (user): receiver, starts at boot, restarts on failure
#   - netradar-update.timer (user): GitHub auto-update every 2 minutes
#   - netradar-monitor.service (system): power/shutdown/internet/receiver event log
#   - persistent, size-capped journal and the hardware watchdog (system drop-ins)
#
#   bash scripts/pi_install_service.sh             install + start (asks for sudo once)
#   bash scripts/pi_install_service.sh --user-only user units only, no sudo; the station
#                                                  monitor runs as a user service instead
#   bash scripts/pi_install_service.sh --system    only the sudo parts (monitor system unit,
#                                                  persistent journal, watchdog); run with a terminal
#   bash scripts/pi_install_service.sh --uninstall stop + remove (event logs are kept)
#   bash scripts/pi_install_service.sh --status    services, timer, recent events
#   bash scripts/pi_install_service.sh --events    the event report (power cuts etc.)
#   bash scripts/pi_install_service.sh --channel stable|main
#                                                  choose what auto-update follows (docs/OPERATIONS.md)
#
# NETRADAR_NO_WATCHDOG=1 skips the hardware watchdog.
set -Eeuo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNITS=(netradar.service netradar-update.service netradar-update.timer)
LOG_DIR="${NETRADAR_LOG_DIR:-$HOME/netradar-logs}"
SYSTEM_UNIT=/etc/systemd/system/netradar-monitor.service
USER_MONITOR="$UNIT_DIR/netradar-monitor.service"
JOURNALD_DROPIN=/etc/systemd/journald.conf.d/netradar.conf
WATCHDOG_DROPIN=/etc/systemd/system.conf.d/netradar-watchdog.conf
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"

info() { printf '[NetRadar] %s\n' "$*"; }
warn() { printf '[NetRadar] UYARI: %s\n' "$*"; }
die() { printf '[NetRadar] HATA: %s\n' "$*" >&2; exit 1; }

[[ "$(uname -s)" == "Linux" ]] || die "Bu script Raspberry Pi (Linux) içindir."
command -v systemctl >/dev/null 2>&1 || die "systemd bulunamadı."

monitor_groups_line() {
    # Journal access (who shut the Pi down) and vcgencmd (under-voltage) need these groups.
    local group groups=()
    for group in adm systemd-journal video; do
        getent group "$group" >/dev/null 2>&1 && groups+=("$group")
    done
    if ((${#groups[@]})); then
        printf 'SupplementaryGroups=%s\n' "${groups[*]}"
    else
        printf '# SupplementaryGroups: none of adm/systemd-journal/video exist\n'
    fi
}

install_user_units() {
    mkdir -p "$UNIT_DIR"
    local unit
    for unit in "${UNITS[@]}"; do
        sed "s|@ROOT@|$ROOT|g" "$ROOT/deploy/systemd/$unit" > "$UNIT_DIR/$unit"
    done
    # Linger starts the user services at boot without anyone logging in.
    if [[ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null || true)" != "yes" ]]; then
        info "Açılışta kendiliğinden başlaması için linger açılıyor..."
        sudo loginctl enable-linger "$USER"
    fi
    systemctl --user daemon-reload
    systemctl --user enable --now netradar.service netradar-update.timer
}

install_user_monitor() {
    # Fallback without sudo: the same monitor as a user service. Skipped once the
    # system unit exists, so two monitors never write the same logs.
    command -v python3 >/dev/null 2>&1 || die "python3 bulunamadı (izleme servisi için gerekli)."
    if [[ -e "$SYSTEM_UNIT" ]]; then
        info "Sistem izleme servisi kurulu; kullanıcı izleme servisi kurulmadı."
        return 0
    fi
    mkdir -p "$LOG_DIR" "$UNIT_DIR"
    sed -e "s|@ROOT@|$ROOT|g" -e "s|@LOGDIR@|$LOG_DIR|g" \
        "$ROOT/deploy/systemd/netradar-monitor-user.service" > "$USER_MONITOR"
    systemctl --user daemon-reload
    systemctl --user enable netradar-monitor.service >/dev/null
    systemctl --user restart netradar-monitor.service
    info "İzleme servisi kullanıcı servisi olarak çalışıyor (sudo ile --system bunu sistem servisiyle değiştirir)."
}

remove_user_monitor() {
    if [[ -e "$USER_MONITOR" ]]; then
        systemctl --user disable --now netradar-monitor.service 2>/dev/null || true
        rm -f "$USER_MONITOR"
        systemctl --user daemon-reload
    fi
}

install_system_parts() {
    command -v python3 >/dev/null 2>&1 || die "python3 bulunamadı (izleme servisi için gerekli)."
    remove_user_monitor
    mkdir -p "$LOG_DIR"
    local groups_line
    groups_line="$(monitor_groups_line)"
    sed -e "s|@ROOT@|$ROOT|g" -e "s|@USER@|$USER|g" -e "s|@LOGDIR@|$LOG_DIR|g" \
        -e "s|@GROUPS_LINE@|$groups_line|" "$ROOT/deploy/systemd/netradar-monitor.service" |
        sudo tee "$SYSTEM_UNIT" >/dev/null

    info "Journal kalıcı yapılıyor (elektrik kesilse de loglar kalsın, en fazla 100 MB)..."
    sudo install -D -m 0644 "$ROOT/deploy/systemd/journald-netradar.conf" "$JOURNALD_DROPIN"
    sudo mkdir -p /var/log/journal
    sudo systemd-tmpfiles --create --prefix /var/log/journal >/dev/null 2>&1 || true
    sudo systemctl restart systemd-journald

    if [[ -n "${NETRADAR_NO_WATCHDOG:-}" ]]; then
        info "Watchdog atlandı (NETRADAR_NO_WATCHDOG)."
    elif [[ -e /dev/watchdog || -e /dev/watchdog0 ]]; then
        info "Donanım watchdog'u açılıyor (sistem donarsa Pi kendiliğinden yeniden başlar)..."
        sudo install -D -m 0644 "$ROOT/deploy/systemd/watchdog-netradar.conf" "$WATCHDOG_DROPIN"
        sudo systemctl daemon-reexec
    else
        warn "/dev/watchdog yok; donma durumunda otomatik yeniden başlatma kurulamadı."
    fi

    sudo systemctl daemon-reload
    sudo systemctl enable netradar-monitor.service >/dev/null
    sudo systemctl restart netradar-monitor.service
}

check_boot_resilience() {
    # Report only; these are not changed automatically because a mistake can stop the Pi booting.
    if grep -qw 'fsck.repair=yes' /proc/cmdline 2>/dev/null; then
        info "OK: elektrik kesintisinden sonra açılışta dosya sistemi otomatik onarılıyor (fsck.repair=yes)."
    else
        warn "fsck.repair=yes açılış parametrelerinde yok. /boot/firmware/cmdline.txt satırının sonuna ekleyin."
    fi
    if systemctl is-active --quiet systemd-timesyncd 2>/dev/null || systemctl is-active --quiet chrony 2>/dev/null; then
        info "OK: saat internetten senkronize ediliyor (Pi'de pil/RTC yok)."
    else
        warn "Saat senkronizasyonu (systemd-timesyncd/chrony) çalışmıyor; olay saatleri yanlış olabilir."
    fi
    if command -v fake-hwclock >/dev/null 2>&1; then
        info "OK: fake-hwclock kurulu (açılışta saat son kayıtlı zamandan başlar)."
    fi
    if command -v nmcli >/dev/null 2>&1; then
        local wifi
        wifi="$(nmcli -t -f NAME,TYPE,AUTOCONNECT connection show 2>/dev/null | grep -E ':(802-11-wireless|802-3-ethernet):' || true)"
        if grep -q ':no$' <<<"$wifi"; then
            warn "Otomatik bağlanmayan ağ profili var: $(grep ':no$' <<<"$wifi" | cut -d: -f1 | tr '\n' ' ')"
        else
            info "OK: ağ profilleri açılışta otomatik bağlanıyor."
        fi
    fi
}

ENV_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/netradar.env"
HISTORY_DIR="${NETRADAR_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/netradar}"

configured_channel() {
    local line value=""
    if [[ -f "$ENV_FILE" ]]; then
        while IFS= read -r line; do
            [[ "$line" == NETRADAR_UPDATE_BRANCH=* ]] && value="${line#NETRADAR_UPDATE_BRANCH=}"
        done < "$ENV_FILE"
    fi
    printf '%s\n' "${value:-stable}"
}

switch_channel() {
    # Point the local checkout at a deployment channel without changing any file under
    # the running service: the next netradar-update run fast-forwards, validates and
    # checks readiness as usual.
    local channel="$1" head tmp
    [[ "$channel" =~ ^[A-Za-z0-9._-]+$ ]] || die "Geçersiz kanal adı: $channel"
    [[ -z "$(git -C "$ROOT" status --porcelain --untracked-files=no)" ]] ||
        die "Pi'de commit edilmemiş değişiklik var; önce onları kaydedin veya geri alın."
    git -C "$ROOT" fetch --quiet origin "$channel" ||
        die "origin/$channel bulunamadı. Önce Mac'ten bir main commit'ini yükseltin: scripts/promote_stable.sh <commit>"
    head="$(git -C "$ROOT" rev-parse HEAD)"
    git -C "$ROOT" merge-base --is-ancestor "$head" "refs/remotes/origin/$channel" ||
        die "origin/$channel çalışan sürümü (${head:0:7}) içermiyor; geçiş sürümü geri alırdı. Bu commit'i veya daha yenisini $channel kanalına yükseltin."
    git -C "$ROOT" switch --quiet -C "$channel" "$head"
    git -C "$ROOT" branch --quiet --set-upstream-to="origin/$channel" "$channel"
    mkdir -p "$(dirname "$ENV_FILE")"
    tmp="$(mktemp "$ENV_FILE.XXXXXX")"
    { [[ ! -f "$ENV_FILE" ]] || grep -v '^NETRADAR_UPDATE_BRANCH=' "$ENV_FILE" || true; } > "$tmp"
    [[ "$channel" == "stable" ]] || printf 'NETRADAR_UPDATE_BRANCH=%s\n' "$channel" >> "$tmp"
    mv -f "$tmp" "$ENV_FILE"
    info "Otomatik güncelleme kanalı: $channel (çalışan sürüm ${head:0:7}, dosyalar değişmedi)."
    info "Sonraki denetim 2 dakika içinde; hemen denemek için: systemctl --user start netradar-update.service"
}

show_deploy_status() {
    local commit branch
    commit="$(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || echo '?')"
    branch="$(git -C "$ROOT" symbolic-ref --quiet --short HEAD 2>/dev/null || echo detached)"
    info "Çalışan checkout: $commit ($branch) · otomatik güncelleme kanalı: $(configured_channel)"
    if [[ -f "$HISTORY_DIR/deployments.jsonl" ]]; then
        info "Son güncelleme denemeleri:"
        tail -n 5 "$HISTORY_DIR/deployments.jsonl"
    fi
    if [[ -f "$HISTORY_DIR/receiver-restarts.jsonl" ]]; then
        info "Son alıcı yeniden başlatmaları:"
        tail -n 5 "$HISTORY_DIR/receiver-restarts.jsonl"
    fi
}

install_all() {
    [[ -d "$ROOT/.git" ]] || die "$ROOT bir git klonu değil."
    local branch
    branch="$(git -C "$ROOT" symbolic-ref --quiet --short HEAD || true)"
    [[ "$branch" == "$(configured_channel)" ]] ||
        warn "Pi '$branch' branch'inde; otomatik güncelleme '$(configured_channel)' kanalını izler. Geçiş: --channel $(configured_channel)"
    info "Kurulum için sudo şifresi bir kez sorulabilir."
    install_user_units
    install_system_parts
    check_boot_resilience
    info "Kuruldu. Elektrik gidip gelince Pi açılır, alıcı ve izleme kendiliğinden başlar."
    info "Olay kaydı: $LOG_DIR/olaylar.log   ·   özet: $LOG_DIR/rapor.md"
    info "Rapor: bash scripts/pi_install_service.sh --events   (Mac'ten: ./start.sh --events)"
}

install_user_only() {
    [[ -d "$ROOT/.git" ]] || die "$ROOT bir git klonu değil."
    install_user_units
    install_user_monitor
    check_boot_resilience
    warn "sudo gerektiren parçalar kurulmadı: sistem izleme servisi, kalıcı journal, watchdog."
    warn "Bir terminalden (şifre sorar): bash scripts/pi_install_service.sh --system"
    info "Loglar: journalctl --user-unit netradar.service (adm grubu; journal kalıcı değilse --user boş görünür)."
}

uninstall_all() {
    remove_user_monitor
    systemctl --user disable --now netradar-update.timer netradar.service 2>/dev/null || true
    local unit
    for unit in "${UNITS[@]}"; do rm -f "$UNIT_DIR/$unit"; done
    systemctl --user daemon-reload
    if [[ -e "$SYSTEM_UNIT" || -e "$WATCHDOG_DROPIN" || -e "$JOURNALD_DROPIN" ]]; then
        sudo systemctl disable --now netradar-monitor.service 2>/dev/null || true
        sudo rm -f "$SYSTEM_UNIT" "$WATCHDOG_DROPIN" "$JOURNALD_DROPIN"
        sudo systemctl daemon-reexec
        sudo systemctl restart systemd-journald
    fi
    info "Servisler, izleme ve watchdog kaldırıldı. Olay kayıtları $LOG_DIR içinde duruyor."
}

case "${1:-}" in
    "") install_all ;;
    --user-only) install_user_only ;;
    --system) install_system_parts; check_boot_resilience ;;
    --uninstall) uninstall_all ;;
    --channel)
        [[ -n "${2:-}" ]] || die "Kullanım: --channel stable|main"
        switch_channel "$2"
        ;;
    --status)
        show_deploy_status
        systemctl --user --no-pager status netradar.service || true
        systemctl --user --no-pager list-timers netradar-update.timer || true
        systemctl --no-pager status netradar-monitor.service 2>/dev/null ||
            systemctl --user --no-pager status netradar-monitor.service || true
        journalctl --no-pager -n 10 --user-unit netradar-update.service || true
        if [[ -f "$LOG_DIR/olaylar.log" ]]; then
            info "Son olaylar ($LOG_DIR/olaylar.log):"
            tail -n 15 "$LOG_DIR/olaylar.log"
        fi
        ;;
    --events) python3 "$ROOT/tools/station_monitor.py" --log-dir "$LOG_DIR" --report ;;
    *) die "Bilinmeyen argüman: $1" ;;
esac
