# 浮印增量检测与人工录入

[Watch browse.wf glyphs](../.github/workflows/watch-glyphs.yml) 只在 main 上运行，计划每天 UTC 01:17（北京时间 09:17）检查一次。GitHub 实际调度可能延迟。定时任务默认创建 GitHub Issue 并指派 AdminRoc。手动运行默认只预览，notify 选择正式通知模式。test_channel 优先级最高，只验证指派，复用已有测试 Issue，不读取浮印源、不发送 SMTP 邮件、不写正式回执。工作流仅有内容读取和 Issue 写入权限。

## GitHub 通知

每次只汇总未提醒的新路径。可用时以同版本 ExportImages.json 中的公开地址展示缩略图，图片缺失不影响通知。邮箱取决于 GitHub 的参与通知设置。指派成功不等于邮件已到达。

按创建顺序分页读取全部开放和关闭的 Issue，排除拉取请求，只认 github-actions[bot] 的专用回执。每条路径的 SHA-256 和整批校验值保存在正文隐藏注释中。请关闭已处理的 Issue，保留原始回执，不要删除或转移。删除会丢失历史依据。无新增时不读 Issue。分页异常、回执破损则停止，先恢复原文。写入结果不明时不直接重发，下轮从历史恢复，开放记录缺少指派时只修复指派。自然运行失败由独立故障通知监听。故障恢复后关闭对应告警。

## 备用 SMTP

在 Assets 的 Settings → Secrets and variables → Actions 中配置下列仓库 Secrets。不要把实际值写入文件、日志或 Issue。收件人建议使用团队邮件组。

| 名称 | 用途 |
| --- | --- |
| GLYPH_SMTP_HOST | SMTP 服务器主机名 |
| GLYPH_SMTP_PORT | 可省略，默认 465 使用隐式 TLS。587 等其他端口必须支持 STARTTLS |
| GLYPH_SMTP_USER | SMTP 登录名 |
| GLYPH_SMTP_PASSWORD | 邮件服务提供的专用授权码 |
| GLYPH_FROM | 已获准发信的邮箱地址 |
| GLYPH_TO | 接收提醒的邮箱或邮件组地址 |

仅在明确改用邮件时，将 GLYPH_MAIL_ENABLED 设为 true 替换 Issue 渠道。两种渠道的回执独立，切换前先核对仍未收录的路径，以免重复提醒。无新增不连接 SMTP。

## 检测口径

读取 [浮印页](https://browse.wf/glyphs) 的图标排除表并检查关键选择规则。读取页面使用的 ExportFlavour.json，同时解析 [页面数据源](https://github.com/calamity-inc/warframe-public-export-plus) 的 HEAD，按同一提交读取定义和按需读取中文词典。页面缓存可能滞后。按区分大小写的完整路径合并两份 AvatarImageItem，同路径优先使用该提交的记录，排除页面明确隐藏的图标和 Lotus 占位图。通知注明候选出自页面数据、上游或双方。中文不可用时显示语言键。

初始基线为 Item 的 1712 条主路径、4 个别名和 9 条已排除路径。glyph-known.txt 每行是去掉公共前缀 /Lotus/Types/StoreItems/AvatarImages/ 后的路径，不记录编号、账户或图片。同路径换图、改名、更新兑换码不会提醒。新路径可能是旧图别名，需人工审核。来源与基线交集低于页面 1600 条或上游 1700 条、结构不符或一次超过 100 条候选时停止，先查数据变化。

备用渠道每轮合并为一封纯文本邮件。SMTP 接受后才更新 Actions Cache 中的路径回执，后续检查跳过已提醒项。缓存只保存路径。缓存被淘汰、保存失败、SMTP 已接收但连接中断或部分收件人拒收，均可能导致未入基线的候选再次提醒。SMTP 接受不代表已进入收件箱。

## 人工处理

1. 在 Item 按 docs/item-glyphs-g2.md 核对来源、图像、别名及获取方式，使用 scripts/glyphs.py 的 wizard、preview、apply 完成录入并运行校验。只在审核通过的登记表上同步。
2. 在 Assets 根目录执行下面的命令。第一条仅本地更新已核对路径，拒绝删除既有路径。第二条在线只读预览，不发送邮件。第三条为离线测试。

```powershell
python -B -X utf8 .github/scripts/glyph_watch.py --sync ../Ws-Web-item/data/glyphs/registry.json
python -B -X utf8 .github/scripts/glyph_watch.py
python -B -X utf8 -m unittest discover -s tests -p 'test_glyph*.py'
```

3. 确认 .github/scripts/glyph-known.txt 仅增加本次已处理的路径，随获准的 Assets 更新交付。未核实的候选不要写入基线。无需让公开仓库持有 Item 访问凭据。
