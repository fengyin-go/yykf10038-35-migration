<template>
  <div class="app-shell">
    <aside class="app-side">
      <h1 class="app-title">生态巡护协同台</h1>
      <nav class="nav-list">
        <RouterLink v-for="item in navItems" :key="item.path" :to="item.path" class="nav-item">
          {{ item.label }}
        </RouterLink>
      </nav>
    </aside>
    <main class="app-main">
      <header class="app-head">
        <span class="head-desc">保护站、巡护员和管理局协同记录巡护路线、上报动植物观测、跟踪违法线索、评估栖息地变化并进行年度统计归档。</span>
        <span class="head-user">当前值班：应用开发组</span>
      </header>
      <RouterView />
    </main>
  </div>
</template>

<script setup lang="ts">
const navItems = [{ label: "运营概览", path: "/" }, { label: "时间迁移演练", path: "/temporal-drill" }, { label: "巡护路线", path: "/patrol_route" }, { label: "物种观测", path: "/observation" }, { label: "违法线索", path: "/illegal_clue" }, { label: "栖息地评估", path: "/habitat" }, { label: "红外相机", path: "/camera_trap" }, { label: "样本采集", path: "/sample" }, { label: "突发事件", path: "/incident" }, { label: "社区共管", path: "/community" }, { label: "装备管理", path: "/equipment" }, { label: "培训管理", path: "/training" }, { label: "气象记录", path: "/meteorology" }, { label: "防火监测", path: "/fire_prevention" }, { label: "访客管理", path: "/tourism" }, { label: "科研合作", path: "/research" }, { label: "种质保存", path: "/seed_bank" }, { label: "资金使用", path: "/funding" }, { label: "年度报告", path: "/report" }, { label: "志愿者管理", path: "/volunteer" }, { label: "疫病监测", path: "/disease" }, { label: "植被恢复", path: "/restoration" }]
</script>
