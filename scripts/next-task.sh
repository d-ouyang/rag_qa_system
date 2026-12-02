#!/usr/bin/env bash
# 打印 tasks.md 里下一条未勾选任务（连同它的缩进执行提示），包成可直接粘贴的自包含 prompt。
#
# 用法：
#   scripts/next-task.sh                                  # 打印
#   scripts/next-task.sh | pbcopy                          # 直接进剪贴板，去 Cursor 粘贴
#   scripts/next-task.sh openspec/changes/xxx/tasks.md     # 指定文件
set -euo pipefail

TASKS="${1:-openspec/changes/retry-on-low-recall/tasks.md}"
[ -f "$TASKS" ] || { echo "找不到 $TASKS" >&2; exit 1; }

block="$(awk '
  found && /^## / { exit }
  /^- \[ \]/      { if (found) exit; found = 1 }
  found           { print }
' "$TASKS")"

if [ -z "$block" ]; then
  echo "没有未勾选的任务了。" >&2
  exit 0
fi

id="$(printf '%s\n' "$block" | head -1 | sed -E 's/^- \[ \] ([0-9]+\.[0-9]+).*/\1/')"

cat <<EOF
在 rag-qa-system 仓库执行 openspec 变更 retry-on-low-recall 的任务 ${id}。

先读这两处，不要凭旧上下文：
- ${TASKS} 的 ${id} 条目（含缩进执行提示，按它写的步骤做）
- openspec/config.yaml（TDD 与假红判据）

执行纪律：
先写用例（只写断言）→ 跑 → 确认红在断言（collection error / ImportError / KeyError 属假红，先改测试）
→ 实现到绿 → 变异验证 → 三行证据写回 tasks.md → 勾选。
不要提前做后面的任务；不要打 tag。

=== 任务原文 ===
${block}
EOF
