# 磁带恢复控制台（Tape Recovery Console）

一个 Flask 恢复页，演示"只有一台磁带机、从多卷备份按顺序取回文件"的场景。
仓库附带三卷本地 TAR 模拟磁带。

## 业务模型

- 一次只挂载一卷磁带；挂载后磁带机只能从**当前位置向卷尾**读取，不能回退。
- 卸载后重新挂载同一卷，读头回到**卷首**；每次挂载都计入挂载次数。
- 网页上最多选择 **8 个文件**，并排定**交付顺序**（选中顺序，可上下调整）。
- 用户为两个资源各设上限：
  - **挂载次数上限**（`max_mounts`）
  - **暂存字节上限**（`staging_limit`）
- 一个文件必须**完整读入暂存**后才能交付；按交付顺序交付后立即释放其暂存占用。
- 求解器在两项上限内寻找恢复方案：优先最少挂载次数，其次最低峰值暂存。
- 找不到方案时明确提示无解，并给出调整建议（最小暂存、不同暂存下的最少挂载数）。
- 可模拟"文件读到一半出错"：该轮立即停止，仅**已交付**的文件开放下载。

## 快速启动（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

`PORT` 环境变量可改宿主机端口：`PORT=9000 docker compose up --build`。

镜像以非 root 用户运行，根文件系统只读，`volumes/` 以只读方式挂载。

## 本地运行（不使用 Docker）

```bash
python3 -m pip install -r requirements-dev.txt
python3 scripts/build_sample_volumes.py        # 生成 volumes/*.tar + manifest.json
python3 -m gunicorn --bind 0.0.0.0:8000 wsgi:app
# 或开发模式：FLASK_APP=wsgi:app flask run
```

## 测试

```bash
python3 -m pytest tests/ -q
```

测试覆盖：

- 求解器与**暴力穷举**在 25 组随机小实例上对拍（最少挂载次数完全一致）；
- 前向读取、暂存上限、挂载上限等约束校验；
- 执行器：逐块读取、SHA-256 校验、故障注入、只交付已读全的文件；
- HTTP 接口：参数校验、无解提示、下载权限（未交付文件返回 403）。

## 目录结构

```
app/
  solver.py     # 精确调度搜索（Dijkstra，字典序：挂载次数 → 峰值暂存）
  catalog.py    # 样例卷清单加载与 TAR 完整性校验
  executor.py   # 按计划回放：挂载 / 前向读取 / 交付 / 故障注入
  __init__.py   # Flask 应用与路由
  templates/    # 页面模板
  static/       # 样式与前端脚本
scripts/build_sample_volumes.py   # 生成确定性样例 TAR 卷 + manifest
volumes/        # 三卷样例磁带（tape-a/b/c.tar）与 manifest.json
tests/          # pytest 测试
```
