#!/bin/bash
set -e

if [ "$#" -ne 1 ]; then
    echo "Illegal number of parameters"
    exit 1
fi

REPO_URL="${REPO_URL:-https://github.com/wrwrabbit/Partisan-Telegram-Android.git}"
REPO_BRANCH="${REPO_BRANCH:-masking}"

export GIT_TERMINAL_PROMPT=0

if [ -n "$GITHUB_TOKEN" ]; then
  export GIT_CONFIG_COUNT=2
  export GIT_CONFIG_KEY_0="credential.https://github.com.username"
  export GIT_CONFIG_VALUE_0="x-access-token"
  export GIT_CONFIG_KEY_1="credential.https://github.com.helper"
  export GIT_CONFIG_VALUE_1='!f() { echo "password=$GITHUB_TOKEN"; }; f'
fi

if [ -d "Partisan-Telegram-Android" ]; then
  if [ "$(git -C Partisan-Telegram-Android config --get remote.origin.url 2>/dev/null || true)" != "$REPO_URL" ] ||
     [ "$(git -C Partisan-Telegram-Android rev-parse --is-shallow-repository 2>/dev/null || true)" != "true" ] ||
     [ "$(git -C Partisan-Telegram-Android config --get remote.origin.promisor 2>/dev/null || true)" != "true" ]; then
    rm -rf Partisan-Telegram-Android
  fi
fi

if [ -d "Partisan-Telegram-Android" ]; then
  cd Partisan-Telegram-Android
  OLD_HEAD="$(git rev-parse HEAD 2>/dev/null || true)"
  git fetch --depth=1 --no-tags --filter=blob:none origin "$REPO_BRANCH" || exit 1
  git checkout -f --detach FETCH_HEAD || exit 1
  NEW_HEAD="$(git rev-parse HEAD)"
  if [ "$OLD_HEAD" != "$NEW_HEAD" ]; then
    git reflog expire --expire=all --all || true
    git gc --prune=now || true
  fi
  git submodule sync --recursive || exit 1
  git submodule update --init --recursive --depth=1 --filter=blob:none || exit 1
else
  git clone --depth=1 --single-branch --no-tags --filter=blob:none --also-filter-submodules -b "$REPO_BRANCH" --recursive --shallow-submodules "$REPO_URL" Partisan-Telegram-Android || exit 1
  cd Partisan-Telegram-Android
  git checkout --detach HEAD || exit 1
  git branch -D "$REPO_BRANCH" || true
  git update-ref -d "refs/remotes/origin/$REPO_BRANCH" || true
fi

cd ..

TARGET_DIR="$1/Partisan-Telegram-Android"
mkdir -p "$TARGET_DIR"
for entry in Partisan-Telegram-Android/* Partisan-Telegram-Android/.[!.]* Partisan-Telegram-Android/..?*; do
  [ -e "$entry" ] || [ -L "$entry" ] || continue
  case "$(basename "$entry")" in
    .git) continue ;;
  esac
  cp -a "$entry" "$TARGET_DIR/"
done
find "$TARGET_DIR" -name .git -prune -exec rm -rf {} +
