# Git Push 纪律

> 本文件是仓库内的 push/push 安全规范，面向维护者与贡献者。
> 配套实现：`.githooks/pre-commit`（提交前）、`.githooks/pre-push`（推送前）。
> 2026-12-31正式修订：预推送入口调用`push_guard.py`，保留最终树凭据/敏感文件全量检查，并逐个检查目标远端尚未持有的提交。真实远端基线不可验证时fail-closed，不用缓存或关闭检查过关。源码候选尚需独审，本规则未安装到main。

---

## 1. 为什么需要这套纪律

**push 是单向闸门。** 本地 commit 可以随便改（`amend`、`rebase`、`reset`），一旦 push 到公开仓库就是覆水难收 —— 而且公开仓库的 push 事件会被自动化程序在**几分钟内**爬取。

**最关键的一条认知**：如果凭证被推了上去，**"删掉文件再提交一次"是无效的**。Git 历史不可变，那条记录永远都在。唯一有效的解药是**吊销/轮换该凭证** —— 让历史里那串字符变成废纸。

所以纪律的目标不是"永不泄露"，而是：**分层拦截，且泄露后影响可控**。

---

## 2. 三层防护模型

| 层 | 位置 | 拦什么 | 能否被绕过 |
|:--|:--|:--|:--|
| **L1 本地提交** | `.githooks/pre-commit` | 本次 staged 的敏感文件名 + 敏感形态 | 能（`--no-verify`） |
| **L2 本地推送** | `.githooks/pre-push` / `push_guard.py` | 实际ref/sha的最终树凭据/文件名全量＋未持有历史逐提交检查＋本地身份 | 能被人为禁用，所以本流程禁止绕过 |
| **L3 CI** | GitHub Actions | 全历史密扫（需另建，见 §6 待办） | 需仓库权限 |
| **L4 服务端** | GitHub Push protection | 已知 200+ 凭证格式 | **不能**（bypass 需留审计记录） |

任何一层都不单独可靠 —— 本地层能被 `--no-verify` 绕过，所以**必须有服务端层兜底**；服务端层只认已知格式，所以**本地层的形态扫描仍然必要**。

### 为什么 pre-push 不能被 pre-commit 取代

- `pre-commit` 只看 **staged** 的改动
- `push` 包含每个ref的最终内容与接收方尚未持有的历史；它不是简单的「本地领先缓存main」。

一次push可能带20个提交，其中第3个夹了秘密、第4个又删除，最终树检查抓不到第3个。因此最终树的凭据/敏感文件检查始终全量，新增历史还须逐提交扫描，合并的侧线也不能漏。远端已持有的非秘密部署信息/旧提交身份不重复误拦，但它们不能让最终树里的秘密或敏感文件获豁免。

### 扫描区间的来源：stdin 而非 `origin/main`

`git push` 会把**本次实际要推的 ref/sha** 通过 stdin 交给 `pre-push`（每行 `<local ref> <local sha> <remote ref> <remote sha>`）。门禁**逐 ref** 解析它并据此计算区间：

| 情形 | 扫描区间 |
|:--|:--|
| 远端已有该ref | 最终树全量凭据/文件名；逐提交检查local可达、协商remote_sha不可达的历史，remote对象必须可验证 |
| 新分支（remote_sha全零） | 读取真实目标远端main并验证本地对象；最终树全量检查，逐提交检查该远端尚未持有的历史，不用origin/main缓存 |
| 远端确认没有main | 不豁免任何本地历史，保守全量逐提交扫描 |
| 远端查询/对象验证失败 | fail-closed，不把不可达当空基线，不自动fetch/改认证 |
| 删除ref（local_sha全零） | 只跳过内容，本地身份静态检查仍适用 |
| stdin为空/格式错误 | fail-closed，不猜推送对象或静默放过 |

> 早期版本把区间硬编码为 `origin/main..HEAD`。那是「本地领先 main 的量」，与「本次推出去的东西」是**两个语义** ——
> 推非 HEAD 分支、`git push --all`、一次推多个 ref 时，区间会算错甚至为空，导致密钥密扫与敏感文件名检查**一起静默失效**。
> 改用 stdin 的真实推送对象后，这类漏扫被根除。

2026-12-31进一步区分检查维度：秘密/文件名的最终树检查不排除任何目录（含hooks），新增提交中的秘密/敏感文件/私有部署特征/作者与提交者全部检查，输出不含命中值/身份地址。已有gitleaks时仍保留完整可达历史检测；无gitleaks的正则是有限格式保护，不冒充万能。

---

## 3. 安装（每台机器一次）

```bash
git config core.hooksPath .githooks
```

验证（两入口需可执行，Python辅助脚本需可读）：

```bash
git config core.hooksPath        # 应输出 .githooks
git ls-files -s .githooks/       # pre-commit/pre-push入口应为100755
```

> ⚠️ 设置 `core.hooksPath` 后，`.git/hooks/` 下的钩子**不再生效**。本仓库已把 pre-commit 一并迁入 `.githooks/`，不会丢失原有的 `.env` 拦截。

> ⚠️ **身份前置**：`pre-push` 会校验 `git config user.email` 是否落在邮箱白名单内（见 §9）。新 clone 的机器若未配置，推送会被拦下并打印修复命令 —— 这是**期望行为**，不是故障。

预推送需要Python和Git；解释器缺失直接阻断，不回退到漏检查的路径。门禁测试见`.githooks/test_push_guard.py`，在指定owned输出目录运行，使用合成Git仓/本地裸远端，不访问真实外网或生产refs。

---

## 4. 每次 push 前 30 秒自检

```bash
# ① 改动面：有没有意料之外的文件
git diff origin/main..HEAD --stat

# ② 敏感形态扫描
git diff origin/main..HEAD | grep -nE 'sk-[A-Za-z0-9]{20,}|ghp_|AKIA[0-9A-Z]{16}|PRIVATE KEY'

# ③ 确认远端与分支（别推错仓库）
git remote -v && git branch --show-current

# ④ 确认领先几条
git log origin/main..HEAD --oneline
```

任意一条有命中 —— 停下来查清楚再推。

> 说明：上面的 `origin/main..HEAD` 表示「本地领先 main 的量」，此处以「推 main」为例；
> 推其它分支或一次推多个 ref 时，请把 `origin/main` 换成对应的远端 ref。
> 门禁本身**不依赖**这个区间（它从 stdin 解析真实推送对象，见 §2），这里仅作人工复核参考。

---

## 5. Force push 纪律

本仓库历史上因清理敏感数据（filter-repo）多次强制推送过。**转 public 后必须停止。**

| 规则 | 说明 |
|:--|:--|
| 共享分支（main）禁 force push | 由 GitHub 分支保护兜底 |
| 必须时用 `--force-with-lease` | 带租约校验：若远端已被他人更新则拒绝。**不是 `--force`** |
| 先 `git fetch` 再推 | `--force-with-lease` 依赖本地记录的远端 hash；长期不 fetch 会退化成 `--force` |
| 历史错误优先 `git revert` | 保留审计轨迹，而不是 `reset` + 强推抹掉事件线索 |

---

## 6. 待办（本仓库尚未完成）

- [ ] **L3**：CI 增加 gitleaks job（需 `fetch-depth: 0`，否则只看最新 commit，中间 commit 的密钥会漏）
- [ ] **L4**：转 public 后开启 GitHub Secret scanning + Push protection，并为 main 开启分支保护（禁 force push）
  - ⚠️ 这几项能力在**私有仓免费版不可用**（设置页会提示需升级）；其中 Secret scanning 与账户级 Push protection 在转 public 后**自动生效**，Dependabot alerts / Private vulnerability reporting / 分支保护需手动开启。正确顺序 = 先转 public，再（几分钟内）点完手动项
- [ ] **转 public 前**：跑一次**全历史**扫描，而不只是工作树
- [x] **转 public 前**：跑一次**全历史**扫描，而不只是工作树 —— 2026-09-13 完成（commit 邮箱全历史重写 + 全 refs 复扫）
- [x] 决策：历史提交中的作者邮箱是否暴露 —— 已决策**不暴露**，全历史 author/committer 已重写为 GitHub noreply
  - 详见 `operations/CHG-20260913T124409-world-deduction.md` 与 `decisions/world-deduction/0017-history-rewrite-discipline.md`

---

## 7. 事故响应（顺序不能错）

| 时间 | 动作 |
|:--|:--|
| 0–5 min | 确认泄露类型与影响面；确认仓库公私状态 |
| **5–15 min** | **吊销 / 轮换凭证 —— 先做这一步** |
| 之后 | 视需要用 `git filter-repo` 清理历史（破坏性，需强推 + 全员 re-clone） |
| 之后 | 查服务方审计日志，确认泄露期间有无异常使用 |

**第 2 步不能省，也不能往后放。** 清理历史是"消疤"，吊销才是"治疗"。

---

## 8. 误报处理

门禁用的是**形态判据**（高熵 / 已知前缀正则），不是文件名黑名单 —— 因为后者拦不住写在 `.py`、`.ts` 里的硬编码凭证。

已内置降噪：扫描时跳过常见注释行（`#`、`//`、`*`、`<!--` 开头），并排除 `.githooks/` 自身。

若仍误报：

1. 确认是否真的只是文档/示例 —— 若是，优先改成不含真实形态的占位描述
2. 确需放行：加入 `.gitleaksignore`
3. 紧急绕过：`git commit --no-verify` / `git push --no-verify`（会被 CI 与 Push protection 再拦）

---

## 9. pre-push 的邮箱白名单与环境变量

`pre-push` 的第 3 关（提交身份）与第 4 关（本地身份静态自检）会**拦截**白名单之外的提交身份 ——
目的是防止个人邮箱随公开历史泄露（commit 的 author 与 committer 两个字段都会随公开历史可见）。

**内置白名单**：`*@users.noreply.github.com`（GitHub 隐私地址）、`*@local`（本地匿名占位）。

| 环境变量 | 默认 | 作用 |
|:--|:--|:--|
| `WORLDSIM_EMAIL_ALLOWLIST` | 空 | 追加放行的邮箱 glob（空格分隔），叠加在内置白名单之上 |
| `WORLDSIM_LOCAL_FEATURE_SCAN` | `1` | 新增历史的私有部署特征检查；本正式修复保持1，不靠切0过关。既有0模式也不关闭凭据/文件名/身份保护，改变信息公开政策须单独批准 |

被拦时的修复：

```bash
git config user.email "<你的 *@users.noreply.github.com 地址>"
```

该地址可在 GitHub 设置页（Settings → Emails → Keep my email addresses private）查到。

若确有正当理由保留其它地址（例如开源后贡献者使用工作邮箱），显式放行：

```bash
export WORLDSIM_EMAIL_ALLOWLIST="someone@example.com"
```
