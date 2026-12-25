#!/usr/bin/env bash
# PreToolUse hook (Bash): allow pushes to feature branches, block anything that updates main/master/develop on GitHub.
# Blocked: pushes to main/master/develop, force pushes, remote deletes, 'gh pr merge', 'gh stack merge' and 'gh stack sync' (rebases, then force-pushes).
# Allowed: plain pushes to other branches, 'gh stack push' and 'gh stack submit' (they only push the stack's own branches, never the trunk).
# A push whose target cannot be read from the command is blocked, e.g. 'git push origin $BRANCH'.
input=$(cat)
cmd=$(jq -r '.tool_input.command // empty' <<<"$input")
cwd=$(jq -r '.cwd // empty' <<<"$input")
cwd=${cwd:-$PWD}

protected='^(main|master|develop)$'

block() {
  echo "Blocked by ~/.claude/hooks/block-push.sh: $1. Name an allowed branch explicitly ('git push origin <branch>'), or ask the user to run it with '! <command>'." >&2
  exit 2
}

check_branch() {
  local branch=${1#refs/}
  branch=${branch#heads/}
  if [[ $branch =~ $protected ]]; then
    block "pushing to '$branch' is done by the user"
  fi
}

# For a push that names no branch: git picks the target from the current branch and the push config
check_current_branch() {
  local git_flags=$1 branch upstream
  if [[ -n $git_flags ]] || grep -qwE 'cd|pushd|checkout|switch|worktree|branch|config|stack|symbolic-ref' <<<"$text"; then
    block "the branch or directory may change before the push runs, so the target is unclear"
  fi
  if [[ $(git -C "$cwd" config --get push.default) == matching ]] || git -C "$cwd" config --get-regexp '^remote\..*\.(push|mirror)$' >/dev/null; then
    block "the git config can push other branches than the current one"
  fi
  branch=$(git -C "$cwd" symbolic-ref --short -q HEAD) || block "no current branch found"
  check_branch "$branch"
  # The push target can differ from the local name, e.g. a feature branch tracking origin/develop
  if upstream=$(git -C "$cwd" rev-parse --abbrev-ref '@{push}' 2>/dev/null); then
    check_branch "${upstream#*/}"
  fi
}

check_git_push() {
  local git_flags=$1 arg ref
  local -a args positional=()
  read -ra args <<<"$2"
  for arg in "${args[@]}"; do
    case $arg in
      -u | --set-upstream | -q | --quiet | -v | --verbose | -n | --dry-run | --progress | --porcelain | --atomic) ;;
      -*) block "push option '$arg' is not on the allowed list" ;;  # Covers --force*, --delete, --all and --mirror
      *) positional+=("$arg") ;;
    esac
  done

  # The first positional is the remote, the rest are branches
  if ((${#positional[@]} < 2)); then
    check_current_branch "$git_flags"
    return
  fi
  for ref in "${positional[@]:1}"; do
    case $ref in
      +*) block "'$ref' is a force push" ;;
      :*) block "'$ref' deletes or pushes several remote branches" ;;
      HEAD) check_current_branch "$git_flags" ;;
      *[!A-Za-z0-9._/:-]*) block "cannot tell which branch '$ref' is" ;;
      *) check_branch "${ref##*:}" ;;
    esac
  done
}

# One simple command per line: join continuations, drop quotes and redirections, split on shell separators
text=$(tr -d "\"'\\\\" <<<"${cmd//$'\\\n'/ }" | sed -E 's/[0-9]*>&[0-9]//g; s/&?[0-9]*>>?[[:space:]]*[^[:space:];&|]+//g' | tr ';&|()`' '\n')

# Zero or more flags, each optionally followed by one value: -C dir, --no-pager, -R owner/repo
flags='([[:space:]]+-[^[:space:]]+([[:space:]]+[^-[:space:]][^[:space:]]*)?)*'
start='(^|[/{[:space:]])'
git_push="${start}git(${flags})[[:space:]]+push([[:space:]].*)?\$"
gh_merge="${start}gh${flags}[[:space:]]+(stack${flags}[[:space:]]+(sync|merge)|pr${flags}[[:space:]]+merge)([[:space:]]|\$)"

while IFS= read -r line; do
  if [[ $line =~ $gh_merge ]]; then
    block "merging and stack syncing are done by the user"
  fi
  if [[ $line =~ $git_push ]]; then
    check_git_push "${BASH_REMATCH[2]}" "${BASH_REMATCH[5]}"
  fi
done <<<"$text"
exit 0
