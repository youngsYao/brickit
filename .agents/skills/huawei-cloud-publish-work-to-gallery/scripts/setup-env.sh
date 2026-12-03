#!/usr/bin/env bash
# setup-env.sh — 设置 Git Bash 下所需环境变量（必须 source 执行）
#   source $SKILL_DIR/scripts/setup-env.sh
#
# 背景: Git Bash（MSYS2）会把以 / 开头的参数按 POSIX 路径转成 Windows 路径（/v1/... →
#   C:/Program Files/Git/v1/...），api.mjs 会因此请求失败；漏 source 时 api.mjs 自检并 exit 2
#   （提示含本文件绝对路径）。
# 副作用: MSYS_NO_PATHCONV=1 对该 shell 内所有参数生效——此后本地路径（--file、脚本自身路径等）
#   一律写 Windows 形式（C:/...）；POSIX 形式（/c/...、/tmp/...）会被当成本盘符根路径而解析失败。

if [ -n "${BASH_SOURCE[0]:-}" ] && [ "${BASH_SOURCE[0]}" = "$0" ]; then
  echo "⚠️  请用 source 执行: source $0" && return 1 2>/dev/null || exit 1
fi

if [ -n "${MSYSTEM:-}${MSYS:-}" ] && [ "${MSYS_NO_PATHCONV:-0}" != "1" ]; then
  export MSYS_NO_PATHCONV=1
  echo "✅ MSYS_NO_PATHCONV=1"
fi