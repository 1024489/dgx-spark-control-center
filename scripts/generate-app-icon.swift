// 生成 Spark 管理中心应用图标:深蓝紫渐变底 + 闪电 + 火花点,输出 1024 PNG。
// 用法: swift scripts/generate-app-icon.swift macos/SparkManager/Resources/AppIcon-1024.png
// 再由该 PNG 缩出 iconset 并用 iconutil -c icns 生成同目录的 AppIcon.icns。
import AppKit
import CoreGraphics

let size: CGFloat = 1024
let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: Int(size), pixelsHigh: Int(size), bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
NSGraphicsContext.saveGraphicsState()
NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
let ctx = NSGraphicsContext.current!.cgContext

// macOS 圆角方形底
let inset: CGFloat = 0
let radius: CGFloat = size * 0.2237
let rect = CGRect(x: inset, y: inset, width: size - inset*2, height: size - inset*2)
let rounded = CGPath(roundedRect: rect, cornerWidth: radius, cornerHeight: radius, transform: nil)
ctx.addPath(rounded); ctx.clip()

// 对角深蓝→紫渐变
let colors = [NSColor(calibratedRed: 0.055, green: 0.09, blue: 0.28, alpha: 1).cgColor,
              NSColor(calibratedRed: 0.16, green: 0.11, blue: 0.45, alpha: 1).cgColor,
              NSColor(calibratedRed: 0.30, green: 0.17, blue: 0.55, alpha: 1).cgColor] as CFArray
let gradient = CGGradient(colorsSpace: CGColorSpaceCreateDeviceRGB(), colors: colors, locations: [0, 0.55, 1])!
ctx.drawLinearGradient(gradient, start: CGPoint(x: 0, y: size), end: CGPoint(x: size, y: 0), options: [])

// 顶部微光
let glow = CGGradient(colorsSpace: CGColorSpaceCreateDeviceRGB(),
                      colors: [NSColor(white: 1, alpha: 0.16).cgColor, NSColor(white: 1, alpha: 0).cgColor] as CFArray,
                      locations: [0, 1])!
ctx.drawLinearGradient(glow, start: CGPoint(x: 0, y: size), end: CGPoint(x: 0, y: size*0.55), options: [])

// 电网格线(细)
ctx.setStrokeColor(NSColor(white: 1, alpha: 0.05).cgColor)
ctx.setLineWidth(2)
var grid: CGFloat = 128
while grid < size {
    ctx.move(to: CGPoint(x: grid, y: 0)); ctx.addLine(to: CGPoint(x: grid, y: size))
    ctx.move(to: CGPoint(x: 0, y: grid)); ctx.addLine(to: CGPoint(x: size, y: grid))
    grid += 128
}
ctx.strokePath()

// 闪电背后的径向光晕
let halo = CGGradient(colorsSpace: CGColorSpaceCreateDeviceRGB(),
                      colors: [NSColor(calibratedRed: 0.36, green: 0.56, blue: 1.0, alpha: 0.38).cgColor,
                               NSColor(calibratedRed: 0.36, green: 0.56, blue: 1.0, alpha: 0).cgColor] as CFArray,
                      locations: [0, 1])!
ctx.drawRadialGradient(halo, startCenter: CGPoint(x: 512, y: 520), startRadius: 0, endCenter: CGPoint(x: 512, y: 520), endRadius: 400, options: [])

// 闪电主体
func pt(_ x: CGFloat, _ y: CGFloat) -> CGPoint { CGPoint(x: x, y: y) }
let bolt = CGMutablePath()
bolt.move(to: pt(568, 806))
bolt.addLine(to: pt(302, 506))
bolt.addLine(to: pt(448, 494))
bolt.addLine(to: pt(386, 192))
bolt.addLine(to: pt(672, 514))
bolt.addLine(to: pt(518, 526))
bolt.closeSubpath()
ctx.saveGState()
ctx.setShadow(offset: CGSize(width: 0, height: -14), blur: 46, color: NSColor(calibratedWhite: 0.1, alpha: 0.55).cgColor)
let boltColors = [NSColor(calibratedRed: 0.55, green: 0.90, blue: 1.0, alpha: 1).cgColor,
                  NSColor(calibratedRed: 0.29, green: 0.47, blue: 1.0, alpha: 1).cgColor] as CFArray
let boltGradient = CGGradient(colorsSpace: CGColorSpaceCreateDeviceRGB(), colors: boltColors, locations: [0, 1])!
ctx.addPath(bolt)
let boltBounds = bolt.boundingBox
ctx.clip()
ctx.drawLinearGradient(boltGradient, start: CGPoint(x: boltBounds.minX, y: boltBounds.maxY), end: CGPoint(x: boltBounds.maxX, y: boltBounds.minY), options: [])
ctx.restoreGState()

// 火花点
for (cx, cy, r, alpha) in [(826.0, 706.0, 26.0, 0.72), (258.0, 620.0, 18.0, 0.7), (742.0, 328.0, 16.0, 0.8), (322.0, 330.0, 12.0, 0.6)] {
    let dot = CGGradient(colorsSpace: CGColorSpaceCreateDeviceRGB(),
                         colors: [NSColor(calibratedRed: 0.62, green: 0.92, blue: 1.0, alpha: alpha).cgColor,
                                  NSColor(calibratedRed: 0.62, green: 0.92, blue: 1.0, alpha: 0).cgColor] as CFArray,
                         locations: [0, 1])!
    ctx.drawRadialGradient(dot, startCenter: CGPoint(x: cx, y: cy), startRadius: 0, endCenter: CGPoint(x: cx, y: cy), endRadius: r, options: [])
}

// 圆角边框描边(浅色高光圈)
ctx.addPath(rounded)
ctx.setStrokeColor(NSColor(white: 1, alpha: 0.22).cgColor)
ctx.setLineWidth(6)
ctx.strokePath()
// 内侧下缘阴影增深立体感
let inner = CGGradient(colorsSpace: CGColorSpaceCreateDeviceRGB(),
                       colors: [NSColor(white: 0, alpha: 0).cgColor, NSColor(white: 0, alpha: 0.18).cgColor] as CFArray,
                       locations: [0.75, 1])!
ctx.saveGState()
ctx.addPath(rounded); ctx.clip()
ctx.drawLinearGradient(inner, start: CGPoint(x: 0, y: size*0.7), end: CGPoint(x: 0, y: 0), options: [])
ctx.restoreGState()

NSGraphicsContext.restoreGraphicsState()
let png = rep.representation(using: .png, properties: [:])!
let out = URL(fileURLWithPath: CommandLine.arguments[1])
try! png.write(to: out)
print("icon written: \(out.path)")
