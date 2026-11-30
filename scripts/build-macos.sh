#!/bin/sh
# 用命令行 Swift 构建本机可运行应用，不依赖完整 Xcode。
set -eu
SPARK_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
SPARK_PACKAGE="$SPARK_ROOT/macos/SparkManager"
swift build --package-path "$SPARK_PACKAGE" --build-system native --product SparkManager
SPARK_BIN=$(swift build --package-path "$SPARK_PACKAGE" --build-system native --show-bin-path)
SPARK_APP="$SPARK_ROOT/build/Spark 管理中心.app"
mkdir -p "$SPARK_APP/Contents/MacOS" "$SPARK_APP/Contents/Resources"
cp "$SPARK_BIN/SparkManager" "$SPARK_APP/Contents/MacOS/SparkManager"
cp "$SPARK_ROOT/agents/readonly_probe.py" "$SPARK_APP/Contents/Resources/readonly_probe.py"
if [ -f "$SPARK_ROOT/build/SparkManager.icns" ]; then
  cp "$SPARK_ROOT/build/SparkManager.icns" "$SPARK_APP/Contents/Resources/AppIcon.icns"
fi
cat > "$SPARK_APP/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>local.sparkmanager.macos</string>
<key>CFBundleExecutable</key><string>SparkManager</string>
<key>CFBundleName</key><string>Spark 管理中心</string>
<key>CFBundleDisplayName</key><string>Spark 管理中心</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleIconFile</key><string>AppIcon</string>
<key>CFBundleShortVersionString</key><string>0.46.4</string>
<key>CFBundleVersion</key><string>66</string>
<key>LSMinimumSystemVersion</key><string>14.0</string>
<key>NSHighResolutionCapable</key><true/>
<key>NSLocalNetworkUsageDescription</key><string>通过已配置的 SSH 连接读取和管理你的 DGX Spark。</string>
</dict></plist>
PLIST
codesign --force --sign - "$SPARK_APP"
codesign --verify --strict "$SPARK_APP"
printf '本机开发应用已生成：%s\n' "$SPARK_APP"
