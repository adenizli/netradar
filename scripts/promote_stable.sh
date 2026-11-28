#!/usr/bin/env bash
# Promote a reviewed main commit to the production "stable" channel that the Pi follows.
#
#   scripts/promote_stable.sh <commit>          test, show the change list, ask, push
#   scripts/promote_stable.sh <commit> --yes    same without the confirmation prompt
#
# Checks before pushing:
#   - the commit is on main of the GitHub remote (reviewed and merged);
#   - stable only moves forward (fast-forward), never rewinds;
#   - the Python test suite and fixture verification pass in a clean worktree of the
#     exact commit, using this checkout's .venv.
# Run on a development machine, not on the Pi. The Pi deploys the new stable commit on
# its next netradar-update run, with its own validation, readiness check and rollback.
set -Eeuo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

die() { printf '[promote] HATA: %s\n' "$*" >&2; exit 1; }
info() { printf '[promote] %s\n' "$*"; }

[[ -n "${1:-}" ]] || die "Kullanım: scripts/promote_stable.sh <commit> [--yes]"
target="$1"
assume_yes=0
[[ "${2:-}" != "--yes" ]] || assume_yes=1

remote="${NETRADAR_PROMOTE_REMOTE:-}"
if [[ -z "$remote" ]]; then
    upstream="$(git rev-parse --abbrev-ref 'main@{upstream}' 2>/dev/null || true)"
    remote="${upstream%%/*}"
fi
[[ -n "$remote" ]] || die "GitHub remote'u bulunamadı; NETRADAR_PROMOTE_REMOTE ayarlayın."

git fetch --quiet "$remote" main
git fetch --quiet "$remote" stable 2>/dev/null || true
commit="$(git rev-parse --verify --quiet "$target^{commit}")" || die "Commit bulunamadı: $target"
git merge-base --is-ancestor "$commit" "refs/remotes/$remote/main" ||
    die "${commit:0:7}, $remote/main üzerinde değil; önce PR ile main'e alın."

stable=""
if git rev-parse --verify --quiet "refs/remotes/$remote/stable" >/dev/null; then
    stable="$(git rev-parse "refs/remotes/$remote/stable")"
    [[ "$stable" != "$commit" ]] || { info "stable zaten ${commit:0:7}."; exit 0; }
    git merge-base --is-ancestor "$stable" "$commit" ||
        die "stable (${stable:0:7}) ${commit:0:7} commit'inin atası değil; stable geri sarılmaz."
fi

python="$ROOT/.venv/bin/python"
[[ -x "$python" ]] || die ".venv yok: python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt"
worktree="$(mktemp -d "${TMPDIR:-/tmp}/netradar-promote.XXXXXX")"
cleanup() { git worktree remove --force "$worktree" >/dev/null 2>&1 || rm -rf "$worktree"; git worktree prune; }
trap cleanup EXIT
git worktree add --quiet --detach "$worktree" "$commit"
info "${commit:0:7} temiz bir worktree'de test ediliyor..."
(cd "$worktree" && "$python" -m unittest discover -s tests) || die "Testler başarısız; yükseltilmedi."
(cd "$worktree" && "$python" tools/verify_fixtures.py) || die "Fixture doğrulaması başarısız; yükseltilmedi."

info "stable: ${stable:0:7} -> ${commit:0:7}"
if [[ -n "$stable" ]]; then
    git log --oneline --no-decorate "$stable..$commit"
else
    info "(stable kanalı ilk kez oluşturuluyor)"
fi
if (( ! assume_yes )); then
    answer=""
    read -r -p "[promote] Bu commit'i Pi'nin izlediği stable kanalına gönder? [e/H] " answer || true
    [[ "$answer" == [eEyY]* ]] || die "Vazgeçildi."
fi
git push "$remote" "$commit:refs/heads/stable"
info "stable = ${commit:0:7}. Pi bir sonraki güncelleme denetiminde (≤2 dk) doğrulayıp dağıtır."
