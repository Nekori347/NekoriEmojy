# NekoriEmojy v0.3.1｜更流畅的图库体验

这一版主要改善大型图库的日常使用：打开图库、切换分类、导入或整理表情时，界面能更快响应。发送方面新增无损 WebP，也修复了刷新列表和连续操作时容易遇到的几个问题。

## ✨ 静态图新增无损 WebP

在「设置 → 交互 → 发送 → 静态图发送格式」可选择 **原图 / GIF（兼容）/ 无损 WebP**。原图不转换；GIF 保留原有的单帧发送方式；无损 WebP 保留静态图的颜色和透明度。选项只影响通过剪贴板发送的静态图，不会改写图库原件，已有动图继续使用原格式。不同聊天软件接收和显示图片的方式不同。

## ⚡ 浏览和整理图库

- 优化启动时的图库首屏、分类首次打开和返回已浏览分类时的加载。切换分类时减少重复读取和布局计算。
- 批量导入不必等整批结束：已经入库的表情可以先浏览和使用，剩余导入及开启后的 OCR 在后台继续。
- 调整排序、给表情打标签或设置缩略图代表帧时，减少对界面的阻塞。不改动的数据不重复保存，浏览分类并查看标签时也不再额外写入标签顺序。
- 拖放取消、没有变化或保存失败时，不再误报为已完成；修正部分删除与文件重新关联场景，避免操作作用到引用已变化的资源。

## 🔧 发送、快速面板与后台任务

- 修复列表刷新时点击可能取错表情、快捷面板部分点击未触发、长按回车重复触发等问题。改善不同表情连续发送时的剪贴板交接，减少误把软件自身的剪贴板更新当作外部复制的情况。
- 快速面板的搜索、预览和图库变化联动更一致。最近使用与常用记录更贴合本机实际使用，不将本机操作等同于聊天软件已收到。
- 改善重复导入、导入中断后续做、OCR 恢复及备份失败时的反馈。调整后台空闲和休眠恢复时的处理，减少不必要的检测和误判。

## 📦 下载与升级

[Windows 安装版（推荐）](https://github.com/Nekori347/NekoriEmojy/releases/download/v0.3.1/NekoriEmojy-Setup-0.3.1.exe) · [Windows 免安装版](https://github.com/Nekori347/NekoriEmojy/releases/download/v0.3.1/NekoriEmojy-0.3.1-Windows-Portable.zip) · [对应源码](https://github.com/Nekori347/NekoriEmojy/releases/download/v0.3.1/NekoriEmojy-0.3.1-Source.zip) · [SHA-256 校验文件](https://github.com/Nekori347/NekoriEmojy/releases/download/v0.3.1/SHA256SUMS.txt)

可以从软件内检查更新，或从托盘退出旧版后运行新版安装包。请保留原表情库与配置；不需要重新导入表情。旧「静态图转 GIF」开启会迁移为 **GIF（兼容）**，关闭会迁移为 **原图**。

[English](https://github.com/Nekori347/NekoriEmojy/blob/v0.3.1/docs/RELEASE_0.3.1.en.md) · [日本語](https://github.com/Nekori347/NekoriEmojy/blob/v0.3.1/docs/RELEASE_0.3.1.ja.md)
