"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import cross, resource, temporal

# cross / temporal 都是固定前缀路由，必须在 resource 的动态路由 /{module} 之前注册，
# 否则 /api/cross/*、/api/temporal/* 会被 /api/{module} 抢先匹配。
ROUTERS = [cross, temporal, resource]
