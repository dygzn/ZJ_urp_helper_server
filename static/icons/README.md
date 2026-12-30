# 站点标志

`urp.svg` 以 64 × 64 的 `#mark` 作为浏览器标签图标。`#wordmark` 在 168 × 64 的画布里复用同一个 U，补全 RP，配合页头的中文站名。字母继承页面强调色，圆点使用 `--ui-signal`。独立 SVG 按系统明暗切换字母颜色。

安装图标只导出 `#mark`，使用 `viewBox="-13 -14 90 90"`。底色为 `#20201f`，U 为白色，圆点为 `#e84a24`。180px 供 Apple 触屏图标使用，192px 与 512px 供 Web 应用清单使用。

「经典蓝」保留原版的 `urp-classic.svg` 标签图标与站名标记，工具线稿放在同一份 `lucide.svg` 的 `classic-` 分组里。切换外观不修改已安装的应用图标。

# Lucide SVG

来源：https://lucide.dev / https://github.com/lucide-icons/lucide
版本：lucide-static 1.61.0，ISC 许可，详见 LUCIDE-LICENSE。

模板中的静态图标使用官方 SVG 路径。反馈表单、可见范围、回复和空状态等复用 lucide.svg 中的 symbol。统一 24×24 viewBox、1.75px 描边、currentColor，无外部 CDN 或运行时依赖。图标仅为装饰，按钮名称由可见文字或 aria-label 提供。更新时从官方 lucide-static 包同步 SVG 与许可，不手绘路径。
