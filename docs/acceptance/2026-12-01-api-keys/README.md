# 共享模型、个人 API 密钥与额度验收

时间均为 2026 年 12 月 1 日（UTC+8）。所有浏览器截图和模型响应都来自本地合成数据。教师选择模型后，通过正式 API 创建任务，后台 worker 发送请求，受控上游记录收到的模型和推理档位。点击下方截图可以查看原图。

## 15:32–15:46 · 合并测试分支并修复模型配置 · a5635911、8be8d488

组合分支纳入 #389 的管理和计费接口、#390 的教师共享额度展示，以及 #391 的个人密钥与模型配置。个人密钥保存名称、目的地址、协议和凭据。RPM、最大并发属于同一密钥下的具体模型，各推理档位共用模型限额。

| 管理员操作 | 教师操作 |
| --- | --- |
| [开启模型和档位](images/admin-policy.png) · [手机](images/admin-mobile.png) | [密钥和协议](images/key-protocol.png) · [模型配置](images/preset-zh-1440.png) |
| [全局金额和截止日](images/global-allowance.png) · [单用户覆盖](images/user-allowance.png) | [按密钥识题](images/questions.png) · [按配置识别作答](images/submissions.png) · [选择批改模型](images/grading.png) |
| [发布模型](images/admin-publish.png) | [准备资料](images/materials.png) · [资料库识别](images/library-ocr.png) · [资料库检索](images/library-search.png) |

限速和路由参考了厂商的配额范围、模型选择以及成熟路由项目对模型与上游部署的区分。[Gemini](https://ai.google.dev/gemini-api/docs/rate-limits) · [DeepSeek](https://api-docs.deepseek.com/quick_start/rate_limit/) · [LiteLLM](https://docs.litellm.ai/docs/routing) · [New API](https://github.com/QuantumNous/new-api/blob/main/model/ability.go)

## 16:02–16:28 · 调整教师页面和任务返回流程并回归 · ffcc0c65、87fbb08d

管理员撤下最后一个模型后，已打开的教师页面自动显示空状态和零元。重新开放后恢复三个可用组合。桌面实测字段标题 15 px、选项 14 px；手机分别为 17 px、16 px。中英文都按相同层级显示。[返回识别页面](images/recognition-return.png)

| 页面 | 中文桌面 | 中文手机 | 英文桌面 | 英文手机 |
| --- | --- | --- | --- | --- |
| 免费共享模型 | [桌面](images/shared-zh-1440.png) | [手机](images/shared-zh-390.png) | [Desktop](images/shared-en-1440.png) | [Mobile](images/shared-en-390.png) |
| 暂无免费模型 | [桌面](images/empty-zh-1440.png) | [手机](images/empty-zh-390.png) | [Desktop](images/empty-en-1440.png) | [Mobile](images/empty-en-390.png) |
| 我的 API 密钥 | [桌面](images/keys-zh-1440.png) | [手机](images/keys-zh-390.png) | [Desktop](images/keys-en-1440.png) | [Mobile](images/keys-en-390.png) |
| 模型配置 | [桌面](images/preset-zh-1440.png) | [手机](images/preset-zh-390.png) | [Desktop](images/preset-en-1440.png) | [Mobile](images/preset-en-390.png) |
| 百度文档解析 | [桌面](images/ocr-zh-1440.png) | [手机](images/ocr-zh-390.png) | [Desktop](images/ocr-en-1440.png) | [Mobile](images/ocr-en-390.png) |

本轮后端九个分片共收集 12,026 项，跳过 178 项，零失败、零错误。PostgreSQL 专项 103 项通过，前端 2,062 项通过。Chromium 常规套件 332 项通过，另行启动专用重试环境后补跑剩下的一项并通过。原生和中转协议另有 14 项受控请求测试通过。

## 16:35–16:37 · 复现图片误拦 · d6ce3707

测试生成了一张有效的 JPEG，文件大于 150 KiB。#389 会把编码后的请求字节数与管理员填写的 128,000 个输入 token 比较，在厂商收到图片前拒绝请求。第一版修复将字节数与计费预留分开，24 项回归通过。随后负责人确认按金额决定是否允许共享调用，下一版撤销临时加入的 32 MiB 请求限制和手填的模型 token 上限。

## 17:03–17:13 · 按可用金额准入并记录真实余额 · 7e6f23a4

官方 OpenAI、Claude、Gemini 端点先查询输入量。计数用于预算，超过某个固定 token 数不会触发拒绝。自定义中转地址，以及无法确认有免费计数接口的厂商，走正余额准入。成功后按响应中的输入、缓存、思考与输出用量结算。请求可能已计费且用量不明时保留待核对记录。[OpenAI](https://help.openai.com/en/articles/4936856-understanding-and-counting-tokens) · [Claude](https://platform.claude.com/docs/en/build-with-claude/token-counting#pricing-and-rate-limits) · [Gemini](https://ai.google.dev/gemini-api/docs/billing#is-gettokens-billed)

本轮 47 项后端测试通过、40 项前端测试通过，教师端与管理员端生产构建均成功。测试用同一份 110 万 token 的计数验证两种结果：额度充足时发送，额度不足时上游生成次数为零。无预查路径的余额为 0.01 美元时允许调用，实际结算 0.0200025 美元；数据库保留 −0.0100025 美元，下一次上游生成次数为零。大图走完预查、生成和结算。

## 17:15–17:21 · 修复最后一笔验证成功却显示配置变更 · b4e06c16

教师用最后一笔额度测试共享模型，受控上游返回成功，扣费后模型从可选列表消失。浏览器最初收到 HTTP 409。修复后，验证结果根据受测配置及其版本保存，教师随后能看到实际支出。另测了真正的配置变更、后发验证覆盖旧验证、已发送调用只结算一次，以及另一位用户使同一把 Key 用尽时拦住尚未发出的调用。

## 17:21–17:22 · 本地浏览器及三阶段任务复测 · b4e06c16

62 项后端回归通过。浏览器在管理员端将测试用户的周额度设为 0.01 美元，在教师端完成一次费用为 0.015 美元的共享模型验证。验证成功，两端均显示结算余额 −0.005 美元，可用额度为零。[教师端](images/overdraft-teacher.png) · [管理员端](images/overdraft-admin.png)

| 合成任务阶段 | 受控上游实际收到的模型 | 推理档位 |
| --- | --- | --- |
| 识别题目、准备评分标准 | algebra-flash | low |
| 识别学生作答 | algebra-flash | high |
| 批改 | database-chat | 厂商默认，请求中省略 reasoning_effort 字段 |

新任务 `asg_2c5023996f90` 在正式 worker 完成，一题、一份合成作答、一条已保存的评分结果。逐条比对了四次出站请求。四次出站请求与界面一致。

## 17:27–17:31 · 保留厂商默认输出长度并完成最终验收 · e24143eb

最后检查了真正发给厂商的输出参数。业务调用指定长度时沿用原值；未指定时，资金充足的请求沿用接口本身的默认值。免费计数路径在余额不足以覆盖预留时，才缩短本次可用输出。没有免费计数的路径不会把账本中的预留值写进模型请求。

本地 63 项后端回归通过，PostgreSQL 中 9 项共享金额、并发预留与结算相关测试通过。最终浏览器从零创建任务 `asg_19682c6fdb87`，经过识题、评分标准准备、识别作答与批改，结果已入库。模型和档位与上表逐项一致。[四次实际请求](controlled-wire.json)

随后用独立账户重做了 0.01 美元额度的浏览器测试。共享模型成功返回，两端显示 −0.005 美元的结算余额。前后两次操作分开运行，核对上游记录时没有混入其他账户的请求。最终本地复测通过，未发现新的问题。

## 17:50–17:53 · 手机、桌面保存密钥后选模 · d150b5c1

`62bedb3b` 的组合 CI 中，390 像素宽的浏览器用例在点击保存后立即读取请求记录，读到空数组。Playwright 追踪显示，断言结束约 4 毫秒后，模拟接口才开始返回新密钥。其他浏览器分组均通过。[失败用例](https://github.com/SmarTAI-2025/SmarTAI/actions/runs/46617659027/job/142538855264)

测试现在先等待新密钥卡片出现在页面，再核对请求数量、密钥、地址以及 RPM 的归属。产品代码未变。本地 Chromium 在手机（390 像素）和桌面（1280 像素）各执行五次完整流程，覆盖保存密钥、添加模型配置、更改推理档位和提交批改设置。10 次均通过，未发现新的问题。
