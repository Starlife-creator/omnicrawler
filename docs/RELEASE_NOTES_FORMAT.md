# 发布说明（Release Notes）固定格式

> 适用版本：1.3.2 · 配置协议：v5 · 维护状态：现行

**每次发布都按这个格式。** 不靠人记，靠生成器与门禁。

## 1. 为什么要定格式

1.2.5 之前的 `RELEASE_BODY.md` 只有「下载哪个文件 / 怎么装 /
怎么升级 / 安全」—— **完全没有「改了什么」**。
用户能把包下载对，却不知道该不该升级、上次报的 bug 修了没。

## 2. 固定结构（顺序即契约）

| # | 小节 | 内容 |
|---|---|---|
| 1 | `## OmniCrawler vX.Y.Z` | 标题 + 一句构建说明 |
| 2 | **本版改了什么** | 中文，按下面六分法分组 |
| 3 | **What changed in this release** | 英文，同上（人写，不机翻） |
| 4 | 我该下载哪个文件 | 平台 → 文件名对照表 |
| 5 | 怎么装 | 逐平台安装步骤 |
| 6 | 从旧版本升级 | 升级与回滚 |
| 7 | 安全 | 校验和 / SBOM / 签名状态 |

★ **第 2–3 项排在最前面**：用户关心的是「改了什么」，不是「怎么装」。
把它放到最后等于没有。

## 3. 六分法（品牌约定）

来源：[Keep a Changelog 1.0.0](https://keepachangelog.com/en/1.0.0/)。为什么用它：

- 它是当前最广泛被引用的变更分类；
- 六类足够分开「修了 bug」与「修了漏洞」—— 两件事不同严重度；
- 比自己造一套分类更容易被外部读者理解。

| 分类 | 中文小标题 | 放什么 |
|---|---|---|
| `Added` | 新增 | 新功能 |
| `Changed` | 变更 | 行为变化（含归不了类的） |
| `Deprecated` | 即将废弃 | 下个版本会删的 |
| `Removed` | 移除 | 本版已删的 |
| `Fixed` | 修复 | 修了 bug |
| `Security` | 安全 | 漏洞与凭据相关 |

### 中文标题怎么归类

`CHANGELOG.md` 里的 `###` 标题实测有 **71 种**（「修复」「安全修复」
「修复（诊断」「并发与性能」……）。**不要求作者重写历史**，
生成器按关键词归并：

| 标题里出现 | 归到 |
|---|---|
| 安全 / security / 漏洞 / CVE | `Security` |
| 新增 / 新功能 / added | `Added` |
| 移除 / 删除 / 剔除 / removed | `Removed` |
| 废弃 / 即将 / deprecat | `Deprecated` |
| 修复 / fix / 修正 / 修差 | `Fixed` |
| 其他（含没有关键词的） | `Changed` |

★ 安全排**最前**：「安全修复」不能被归成普通修复。

## 4. 真源：`CHANGELOG.md`，不另写一份

发布说明的「改了什么」**直接从 `CHANGELOG.md` 取**，不重复维护第二份。
已有 `check_changelog_released` 保证发布时该版本段存在、且 `## Unreleased` 已清空。

### 英文段怎么写

在该版本段末尾加：

```markdown
### English

- Short, factual bullets. One line each where possible.
- Name the user-visible effect, not the internal refactor.
```

**人写，不机翻。** 机翻的质量不可控，而翻错的「修了什么」比没有更糟。
缺了就在**发布路径上**判红（开发期不管，免得“狼来了”）。

## 5. 怎么生成

```bash
# 仅预览（不要求英文段，开发期可用）
python tools/releasing/generate_release_notes.py --version 1.2.5 --out /tmp/whats-changed.md

# 发布路径（缺英文段直接非零退出）
python tools/releasing/generate_release_notes.py --version 1.2.5 \
  --out /tmp/whats-changed.md --require-english
```

CI 在 `.github/workflows/reusable-finalize-release.yml` 的「组装发布说明」步骤里
**强制**跑 `--require-english`，并把结果 `cat` 进 `RELEASE_BODY.md` 的
**第一个小节之后、下载指引之前**。

## 6. 守卫（`tests/unit/tools/test_release_notes_format.py`）

| 断言 | 它阻止什么 |
|---|---|
| 生成器存在且被工作流调用 | 格式退回去 |
| `--require-english` 在工作流里 | 英文变可选 |
| 改动块在 `RELEASE_BODY` 块内、安装指引之前 | 又被挤到最后 |
| 缺英文段 ⇒ 非零退出 | 「要有英文版」只是口号 |
| 当前版本已带英文段 | 下次发布在这里停下 |
| 「安全修复」归 `Security` | 严重度被抹平 |
| 六分法清单不变 | 随手加分类 |

## 7. 和其他文件的分工

| 文件 | 管什么 |
|---|---|
| `CHANGELOG.md` | 改动的**唯一真源**（中英双语都在这里） |
| 本文件 | 格式本身（怎么排、怎么分类） |
| `docs/releases/RELEASE_REPORT_<ver>.md` | 发布**报告**（验证与信息源与合规条款） |
| `RELEASE_BODY.md`（CI 生成） | 用户在 GitHub Release 页面上看到的那一页 |

★ **不要在 `RELEASE_BODY.md` 里手抄 CHANGELOG**：两份完整段落必然漂。
