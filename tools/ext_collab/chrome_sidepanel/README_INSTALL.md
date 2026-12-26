# Chrome 侧栏安装

1. 在 Chrome 打开 chrome://extensions，启用右上角「开发者模式」。
2. 点「加载已解压的扩展程序」，选择本文件所在的 chrome_sidepanel 文件夹。
3. 在扩展菜单固定「视频复刻交付台」，点击固定图标打开侧栏。
4. 双击上一级目录的启动交付台.bat。点本机页面顶部「复制侧栏配置」，粘贴到侧栏的「Token 或连接配置」，再点「重连」。

侧栏只存本机端口和 Token。端口被占用并自动换号后，重新复制连接配置即可。Token 可读取交付数据、提交回包及在本机使用剪贴板，请保管好。

## 命令入口

在工作区运行：

    tools\ext_collab\.venv\Scripts\python.exe -X utf8 tools\ext_collab\ext_bridge.py desk --episode-dir "完整单集目录"

加 --no-auto-advance 可手动推进，加 --no-open 可禁止启动时打开浏览器。--port 可指定端口。EXT_COLLAB_DESK_TOKEN_FILE 可覆盖默认 Token 文件路径，默认位于 %LOCALAPPDATA%\ext_collab_desk\desk_token.txt。服务仅监听本机回环地址，Ctrl+C 停止。

侧栏使用 Chrome 116 或更新版本。浏览器若限制内嵌页面的剪贴板访问，点击界面按钮时会走本机剪贴板兜底。若侧栏显示在线但需解锁，请检查设置中保存的 Token。
