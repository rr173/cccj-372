#!/usr/bin/env bash
# 可复跑：每次用临时 SQLite 库跑全部测试，-I 隔离环境变量与用户 site 包
set -euo pipefail
cd "$(dirname "$0")"
python3 -I -m unittest discover -s tests -v
