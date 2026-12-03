# brick.it · 把灵感搭出来

用文字描述一个想法，或上传一张照片，把它变成可以查看、编辑和逐块搭建的三维积木模型。

brick.it 将 AI 生成与积木创作工作台连接起来：从多视角参考图、零件装配，到三维预览、自由编辑和作品保存，让灵感逐步成为自己的积木作品。

[在线体验](https://brickit.dpdns.org/) · [效果展示](#效果展示) · [快速开始](#快速开始) · [AI 配置与生成流程](#ai-配置与生成流程)

## 效果展示

![厦门大学颂恩楼：原始照片与积木模型效果对照](docs/images/photo-to-bricks.png)

以厦门大学颂恩楼为例，展示建筑照片与积木场景的视觉对应。上图由 ImageGen 基于提供的原始照片和模型截图生成，图中的积木场景为项目内置示例。

打开内置示例后，可以旋转查看模型、播放逐块搭建过程，再进入自由编辑模式调整零件。

## 核心功能

| 功能 | 可以做什么 |
| --- | --- |
| 文字与图片创作 | 直接描述想法，或上传图片并补充希望保留、修改的细节。 |
| 多视角参考图 | 调用生图模型，生成同一主体的正面、侧面、背面与透视图，为后续建模提供参考。 |
| AI 积木建模 | 根据参考图设计零件装配，并进行碰撞、悬空和连接检查。 |
| 三维查看与逐块搭建 | 拖动旋转、缩放、拆分查看，播放或逐步推进搭建过程。 |
| 自由编辑与零件仓库 | 搜索零件，添加、替换、旋转、改色或删除积木，支持撤销、重做和还原原始模型。 |
| 作品保存与导出 | 将草稿、版本和收藏保存在当前浏览器，导出模型图片与 CSV 零件清单；AI 生成模型还可下载原始 LDraw 文件和生成报告。 |

## 快速开始

### 在线体验

服务已部署在公网服务器，使用浏览器访问 **[https://brickit.dpdns.org](https://brickit.dpdns.org/)** 即可开始，无需在本机安装依赖。

1. **先体验示例**：在首页打开颂恩楼等内置模型，体验三维查看、逐块搭建和自由编辑。
2. **输入创作想法**：回到创作首页，填写文字描述，或上传参考图片并补充修改要求。
3. **生成模型**：确认 AI 服务已配置，点击「生成我的积木模型」，查看参考图生成、积木装配与检查进度。
4. **继续创作**：生成完成后进入工作台查看和编辑，保存版本，或导出图片与零件清单。

可以从这样的描述开始：

> 一座红瓦白墙的厦大校门，带有三个拱形入口。

也可以上传建筑照片，并补充：

> 保留图片中的建筑轮廓，把屋顶改成红色，并增加一个展示底座。

<details>
<summary>可选：在本机运行</summary>

准备 Python 3.12 或更高版本、uv 和 Git，然后执行：

```sh
git clone https://github.com/youngsYao/brickit.git
cd brickit
uv sync
cp .env.example .env
uv run python -m server
```

启动后访问 [http://127.0.0.1:4173](http://127.0.0.1:4173/)。

首次启动会自动下载并校验 LDraw 零件库。已有零件库时，可在 `.env` 中设置 `LDRAW_LIBRARY_PATH` 复用现有目录。未配置 AI 服务时，仍可打开内置示例体验查看与编辑。

</details>

<details>
<summary>可选：将零件目录切换到 PostgreSQL</summary>

默认从本地 LDraw 目录读取。使用 PostgreSQL 时，先安装好 LDraw 零件库，在 `.env` 中填写 `BRICK_IT_PARTS_DATABASE_URL`，然后运行：

```sh
uv sync
uv run python -m scripts.import_parts_catalog
uv run python -m scripts.import_mesh_assets
```

数据库需要支持 `pg_trgm`。导入账号需能创建 `brick_it_catalog` schema 和相关表，并能在数据库尚未安装 `pg_trgm` 时安装扩展。若使用独立的服务账号，为它授予该 schema 的 `USAGE`、表的 `SELECT`，以及 `mesh_assets` 和 `editor_meshes` 的 `INSERT`。目录导入会校验数量并在同一事务中发布，网格导入会用两个内置示例验证还原结果。两个命令都可以重复运行。

导入成功后，在 `.env` 中设置 `BRICK_IT_PARTS_BACKEND=postgres` 并重启。工作台首次使用某个零件时生成网格并写入 PostgreSQL，之后从数据库读取。AI 生成记录按 SHA-256 引用同一份网格，原有 API 返回完整网格，浏览器保存的作品和内置示例照常打开。LDraw 原文件由本地库提供。

切回本地目录时，将 `BRICK_IT_PARTS_BACKEND` 改为 `local` 并重启。保留数据库连接，供之前已转为网格引用的生成任务记录读取。备份此类任务时，同时备份 PostgreSQL 和生成记录目录。数据库暂时不可用时，新结果会保存为带内嵌网格的完整记录。

</details>

<details>
<summary>可选：对接华为云 RDS for PostgreSQL 与 ModelArts MaaS（路线 B 双模型）</summary>

1. **华为云 RDS for PostgreSQL（支持公网 EIP + `ca.pem` SSL 直连调试）**：
   - 在华为云 RDS 控制台下载 SSL 根证书（如 `ca.pem`）放到本地目录（例如 `./certs/ca.pem`）。
   - 在 `.env` 中配置：
     ```env
     BRICK_IT_PARTS_BACKEND=postgres
     BRICK_IT_AUTH_BACKEND=postgres
     BRICK_IT_PARTS_DATABASE_URL=postgresql://<user>:<password>@<rds-eip>:5432/<dbname>
     BRICK_IT_DB_SSLMODE=verify-ca
     BRICK_IT_DB_SSLROOTCERT=./certs/ca.pem
     ```
   - 依次执行连通性自检与建表导入：
     ```sh
     uv run python scripts/check_huaweicloud.py
     uv run python -m scripts.init_auth_db
     uv run python -m scripts.import_parts_catalog
     uv run python -m scripts.import_mesh_assets
     ```
   - 若使用最小权限业务账号运行 Web 服务，建议先用 RDS 管理员账号（`root`）执行一次初始化脚本（完成 `pg_trgm` 扩展与建表），运行期检测到表结构已就绪会自动跳过 DDL；连接池已内置 `check_connection` 与 TCP Keepalive，避免公网 EIP / NAT 空闲断连引发 `503`。

2. **华为云 ModelArts Studio（MaaS）路线 B 双模型协同**：
   - 默认关闭四视角预生图（`BRICK_IT_REFERENCE_IMAGES_ENABLED=false`），上传照片直接驱动建模。
   - 在 `.env` 或右上角「AI 模型设置」中分别配置「积木建模」与「视觉模型」：
     ```env
     BRICKWRIGHT_GENERATION_MODEL=openai/DeepSeek-V3
     OPENAI_API_BASE=https://api.modelarts-maas.com/openai/v1
     OPENAI_API_KEY=<your_maas_api_key>
     BRICK_IT_VISION_MODEL=openai/Qwen2.5-VL-72B-Instruct
     BRICK_IT_VISION_API_BASE=https://api.modelarts-maas.com/openai/v1
     BRICK_IT_REFERENCE_IMAGES_ENABLED=false
     ```
   - 若对接 MaaS `/v2` 或专属推理部署服务未开放 `/models` 接口，可在界面点击「手动输入」直接填写模型名称或推理服务 ID。运行 `uv run python scripts/check_huaweicloud.py --maas` 可快速探测连通性。

</details>

## AI 配置与生成流程

### 配置两个生成环节

打开右上角用户图标中的「AI 模型设置」，分别配置「参考图生成」和「积木建模」两个页签。每个环节都需要填写服务地址与 API Key，获取可用模型并保存。

| 环节 | 模型要求 | 作用 |
| --- | --- | --- |
| 参考图生成 | 支持图片生成与图片编辑的生图模型 | 根据文字或上传照片，生成同一主体的四视角参考图。 |
| 积木建模 | 支持图像理解与工具调用的模型 | 理解参考图，选择零件并设计装配结构，结合检查与渲染反馈修正模型。 |

界面支持兼容 OpenAI 接口的服务地址。两个环节的服务、模型和密钥独立配置，可以使用不同的服务商。

自行运行服务时，也可参考 [环境变量示例](.env.example) 配置：

| 用途 | 环境变量 |
| --- | --- |
| 建模模型 | `BRICKWRIGHT_GENERATION_MODEL` |
| 建模服务地址与密钥（OpenAI 兼容接口） | `OPENAI_API_BASE`、`OPENAI_API_KEY` |
| 生图模型 | `BRICK_IT_IMAGE_MODEL` |
| 生图服务地址与密钥 | `BRICK_IT_IMAGE_API_BASE`、`BRICK_IT_IMAGE_API_KEY` |

### 从输入到积木模型

1. **提供文字或图片**：输入创作描述，或上传参考照片，并说明想要保留或调整的细节。
2. **用生图模型生成多视角图**：将输入交给生图模型，生成同一主体的四视角参考图，包括正面、右侧面、背面和右前方俯视透视图，为后续建模补充形体信息。
3. **进行积木建模**：建模模型结合多视角参考图与文字要求，选择零件、确定位置和方向，构建积木装配。
4. **检查与修正**：执行碰撞、悬空和连接检查，并结合模型渲染与视觉反馈进行修正。视觉评审使用四视角参考图中的透视视图进行对照。
5. **进入创作工作台**：查看生成结果，播放搭建过程，自由编辑并保存作品，按需下载生成文件。

生图模型和建模模型分别产生调用费用；`BRICK_IT_MAX_COST` 控制建模环节的费用估算，不包含参考图生成费用。费用在模型响应后统计，最后一次调用可能超过设置的估算上限。

自行运行时，留空 `BRICK_IT_IMAGE_MODEL` 可使用原有的照片直接建模流程；纯文字创作需要配置参考图生成环节。

## 当前能力与限制

- **照片未覆盖的部分由 AI 推测。** 多视角参考图提供一致的建模参考，背面和遮挡区域仍属于合理推定。
- **结构检查有明确范围。** 生成模型通过的碰撞、悬空和连接检查，不包含实物承重、零件在售情况或实际装配顺序验证；逐块播放展示的是层序搭建示意。
- **编辑后的模型需要重新确认结构。** 自由编辑会改变原始生成结果，当前版本不会自动重新进行完整结构校验。LDraw 文件和生成报告对应原始生成版本；修改后需还原原始模型才能再次下载这些文件。
- **作品保存在当前浏览器。** 草稿和版本按 SHA-256 共用网格，旧作品在打开或保存时迁移。更新后在线打开一次应用，即可断网重开已保存的作品，并还原已保存在本机的原始模型和导出 CSV。清除浏览器站点数据会移除这些本地记录。
- **生成依赖外部 AI 服务。** 输入内容会发送至所配置的模型服务；API Key 保存在运行后端服务的机器上。生成耗时、费用与效果受所选模型、网络和任务复杂度影响。
