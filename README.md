# 产量比较复核（trial-review）

育种员在揭晓品种分配前，用本页锁定产量比较的称重样本，再按随机分配表核对并
生成双侧随机化检验报告。Flask + SQLite，可用 Docker Compose 启动。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

数据保存在命名卷 `trial-data` 的 `/data/trial_review.sqlite3`。生产环境请设置
`SECRET_KEY`（否则自动生成并写入数据卷，重建容器后会话失效）。本地直接运行：

```bash
pip install -r requirements.txt
DATABASE=./instance/trial_review.sqlite3 python3 -m trial_review.wsgi
# 或 gunicorn --bind 0.0.0.0:8000 trial_review.wsgi:app
```

测试：`pip install -r requirements-dev.txt && python3 -m pytest -q`

## 使用流程

### 第一步：上传称重 CSV 并封存样本

列名 `block, plot, weight`（大小写不限，顺序任意，另接受中文列名
`区组/小区/重量`），一行一块小区：

```csv
block,plot,weight
B1,P1,520
B1,P2,480
B2,P3,500
B2,P4,
```

- 最多 60 个区组，每个区组正好两块等面积小区，区组内小区号唯一。
- 重量为 0～10000 的**整克数**；漏称的小区留空（也可写空格）。
- 只要一块漏称，整组排除；两块都称了才纳入。
- 至少一个完整区组才能封存；封存后重量、纳入名单和排除区组即锁定。

### 第二步：上传随机分配 CSV 并生成报告

列名 `plot, variety`，可选 `block` 用于交叉核对（也接受中文列名
`小区/品种/区组`）：

```csv
block,plot,variety
B1,P1,新麦99
B1,P2,control
B2,P3,新麦99
B2,P4,control
```

- 对照写作 `control`、`CK`、`check` 或 `对照`，其余非空值视为新品种。
- 逐个**纳入区组**核对：必须恰有一个新品种小区和一个对照小区；缺小区、小区
  在分配表所属区组与称重表不符都会拒绝。被排除的区组不参与核对。
- 核对通过后计算并保存报告，页面和 `报告 CSV` 下载都给出：
  - 排除区组及原因；
  - 纳入区组列表（新品种/对照小区与重量、每块差 = 新品种 − 对照）；
  - 平均重量差 = 各块差之和 ÷ 纳入区组数（新品种减对照，单位克，6 位小数）；
  - 精确命中数与分配总数、双侧随机化 p 值。

## 随机化检验的口径

每个纳入区组可独立互换新品种与对照，因此参照分布是 `n` 个块差的 `2**n` 种
符号翻转；命中定义为翻转后平均差绝对值 **≥** 实测绝对值（相等算命中），
`分配总数 = 2**n`，最大 `2**60 ≈ 1.15e18`。

计数**精确且不穷举**：符号翻转是双射，分布只取决于各块差的绝对值，于是命中数
等于子集和分布 `∏(1 + z^|d_i|)` 的两尾系数之和（见
`trial_review/domain.py:count_hits`）。多项式系数打包进一个大整数的 64 位槽位，
用移位加法一次算完：60 个区组约 0.1～0.2 秒、几 MB 内存。系数最大 `2**60`，
不会溢出 64 位槽位；算法已对 `n ≤ 12` 及多种 60 块情形与暴力枚举/独立 DP
交叉验证（见 `tests/`）。

## 一致性与并发

- 同一试验编号以**首份成功封存**为准；重复封存返回原记录，不覆盖。
- 报告以 `(experiment_id)` 主键 + `BEGIN IMMEDIATE` 事务写入，同一试验的并发
  或重复提交只有第一份成功写入，其余提示"以先成功的报告为准"。
- 分配表核对、计算或保存失败时不会写任何东西，封存样本与纳入名单保留，可修正
  后重新提交；成功后才锁定该试验的分配与报告。
- CSRF 校验、2 MB 上传上限、UTF-8（含 BOM）或 GB18030 编码、`, ; \t` 分隔符。
- 报告保存失败（数据库错误）不会留下半份报告：事务回滚，封存样本与纳入名单
  保持可复查，重新提交同一分配表即可。

## 文件

```
trial_review/domain.py     解析、排除/纳入规则、平均差、精确随机化计数
trial_review/app.py        Flask 路由、SQLite 事务、CSRF
trial_review/templates/    页面
trial_review/static/       样式
examples/                  可直接上传的示例 CSV（B2 漏称 P4）
tests/                     pytest（含暴力枚举与 DP 交叉验证）
Dockerfile, docker-compose.yml
```
