.PHONY: install backend frontend drill test-backend

install:
	cd backend && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
	cd frontend && npm ci

backend:
	cd backend && ./run.sh

frontend:
	cd frontend && npm run dev

# 观测时间精度升级 · 本地数据迁移演练（纯标准库编排，系统 python3 也可运行；
# 若已创建 .venv 则优先使用，报告写入 backend/var/drill_report.json）
drill:
	cd backend && if [ -x .venv/bin/python ]; then .venv/bin/python scripts/drill_migration.py; else python3 scripts/drill_migration.py; fi

test-backend:
	cd backend && .venv/bin/python -m pytest tests/ -q
