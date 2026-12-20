# Data Hub

[![CI & Docker Publish](https://github.com/yellowdking/Data-hub/actions/workflows/ci-release.yml/badge.svg)](https://github.com/yellowdking/Data-hub/actions/workflows/ci-release.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

轻量级 Docker 数据查重与多表处理服务，支持 Word (`.docx`) / Excel (`.xlsx`, `.xlsm`) / CSV / TSV / TXT / 目录树及挂载目录扫描，提供多库管理、重复项清理、双列表覆盖率对比、多表工作台与多格式报表导出。

## Docker 部署

```yaml
services:
  data-hub:
    image: bbplin/data-hub:latest
    container_name: data-hub
    ports:
      - "28088:8080"
    volumes:
      - /opt/Data_Dedup_Tool/data:/data
    environment:
      - TZ=Asia/Shanghai
      - DATA_HUB_DATA_DIR=/data
      # - APP_PASSWORD=
    restart: unless-stopped
```

启动与升级：

```bash
docker compose up -d
docker compose pull && docker compose up -d
```

访问 `http://<服务器IP>:28088`。

## 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DATA_HUB_HOST` | `0.0.0.0` | 监听地址 |
| `DATA_HUB_PORT` | `8080` | 服务端口 |
| `DATA_HUB_DATA_DIR` | `/data` | 配置、规则、数据库与备份目录 |
| `DATA_HUB_SCAN_ROOTS` | 空 | 可选，允许扫描的容器内挂载目录（多个用 `:` 分隔） |
| `APP_PASSWORD` | 空 | 可选访问密码；留空免登录 |
| `CD2_URL` | 空 | 可选，CloudDrive2 默认服务地址（亦可在页面配置） |
| `CD2_TOKEN` | 空 | 可选，CloudDrive2 API Token（亦可在页面配置） |

## 核心功能

- **数据总库**：多库切换、新建、重命名、`.db` 上传与热备份下载，全文检索、筛选排序、批次撤销与导出（Excel / CSV / TXT）。
- **重复项**：平铺 / 分组视图、智能勾选策略、一键清理与删除前自动 `.bak` 备份。
- **批量导入**：多格式文件拖放上传、文本粘贴、路径前缀自动补全、四分类预览及未识别项人工修正。
- **网盘入库**：对接 CloudDrive2 API，仅扫描待入库目录比对总库，分步选择保留版本并删除对应网盘文件，支持一次性同步/补全媒体库路径与一键移入入库。
- **查重对比**：快速比对当前总库（支持一键入库）与 A/B 双列表覆盖率对比（支持智能编码与精确行双模式及 5 工作表 Excel 导出）。
- **多表处理**：Excel 多工作表与 Word 多表格导入、单表去重、跨表/表内查重、纵向去重合并、横向关联及写回总库。
- **规则设置**：解析实时测试、自定义正则规则、浅色/深色主题、表格密度与 `.bak` 备份恢复。

## 本地开发与测试

```bash
python -m venv .venv
pip install -r requirements.txt
pip install pytest httpx
pytest -v
python -m src.web
```

## 项目结构

```text
Data-hub/
├── src/
│   ├── core/          # 编码解析、规则、扫描、SQLite 仓储、去重与多表引擎、报表导出
│   └── web/           # FastAPI 服务、CLI 入口与极简静态 Web UI
├── tests/             # 核心引擎与 Web API 自动化测试
├── Dockerfile
├── docker-compose.yml
├── pyproject.toml
└── requirements.txt
```

## 开源协议

[MIT License](LICENSE)
