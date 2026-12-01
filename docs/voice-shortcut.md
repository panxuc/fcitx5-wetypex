# 桌面快捷键语音

绑定一个桌面全局快捷键后，按一次开始录音，再按一次结束。悬浮条显示识别进度。最终结果到达时，焦点仍在录音时的窗口才会自动粘贴。Moonlight 使用自己的剪贴板传送快捷键，把文字送到串流主机。

桌面快捷键语音使用设置中选定的录音设备和识别方式。全局上屏会更新本机剪贴板。输入框内的按住说话、上屏和取消流程见[流式语音输入](voice-input.md)。

## 构建和绑定

源码构建时启用 `-DWETYPE_VOICE_PAD=ON`。X11 悬浮条需要 Cairo、Fontconfig、X11、Xrender、Xext 和 Xinerama 的开发包。Wayland 悬浮条需要与 Qt 版本匹配的 LayerShellQt 开发包和运行时插件。Sway 上屏通道需要 `wayland-scanner` 和 xkbcommon 开发包。

| 桌面 | 运行依赖 |
| --- | --- |
| X11 | `xdotool` 和 `xprop` |
| Sway Wayland | `swaymsg` 和支持 data-control 的 `wl-copy` |
| KDE Plasma 6 Wayland | `kdotool`、运行中的 `keymapperd` 和当前会话中的 `keymapper`、wl-clipboard 2.3 或更新版本 |

在桌面的全局快捷键设置里绑定下面的命令，例如 `Ctrl+F11`。如果 Moonlight 独占键盘，可以通过已经配置好的 keymapper 绑定。

```sh
wetypex-voice-pad trigger
```

Moonlight 需要支持客户端剪贴板传送快捷键的版本，例如 Moonlight Qt 6.2 及以后版本。
