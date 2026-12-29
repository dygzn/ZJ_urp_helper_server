# 站点标志

`urp.svg` 中的 `#mark` 是站点原创书页图形。页面引用 64 × 64 的 SVG，书页继承当前文字色，圆点使用 `--ui-signal`。浏览器标签页的独立 SVG 按系统明暗切换书页色。

安装图标沿用同一组路径。导出时使用 `viewBox="-13 -14 90 90"`，在 `#20201f` 实底上用白色书页和 `#f45a34` 圆点。180px 供 Apple 触屏图标使用，192px 与 512px 供 Web 应用清单使用。

# Lucide SVG

来源：https://lucide.dev / https://github.com/lucide-icons/lucide
版本：lucide-static 1.61.0，ISC 许可，详见 LUCIDE-LICENSE。

模板中的静态图标使用官方 SVG 路径。反馈表单、可见范围、回复和空状态等复用 lucide.svg 中的 symbol。统一 24×24 viewBox、1.75px 描边、currentColor，无外部 CDN 或运行时依赖。图标仅为装饰，按钮名称由可见文字或 aria-label 提供。更新时从官方 lucide-static 包同步 SVG 与许可，不手绘路径。
