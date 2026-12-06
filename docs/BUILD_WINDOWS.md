# Windows x64 分发构建

更新器依赖固定的安装身份与资产命名。继续从同一份已校验的 standalone 文件清单生成安装包和便携 ZIP；应用内更新下载便携 ZIP，并检查 GitHub 资产的 SHA-256 和包内文件清单。

- 使用独立构建环境：CPython 3.15.2 x64（官方 NuGet 构建用分发）、Nuitka 4.4.1、PyInstaller 6.22.3、PySide6 6.12.1、MSVC 与 Inno Setup 6。
- 使用该环境安装应用依赖与构建工具；禁止复用携带旧 SQLite 的解释器。构建会记录 SQLite 版本和源 ID，验收另核对最终包内真实 DLL。
- 在已审查的干净源码提交下运行 python build_nuitka.py。使用输出的应用目录和同级 compiler-files.json 作为 scripts/build_distribution.py 的输入。
- 完成安装负载验证、实际旧客户端升级、源码/素材与依赖许可审查后，再上传资产。发布前保留历史 OCR 下载及源码关联。
