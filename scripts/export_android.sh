#!/system/bin/sh
# 数镜 — Android 权限一键导出（在手机 Termux 中运行，或电脑 adb shell 执行）
# 用法（电脑）：adb shell sh /sdcard/export_perms.sh > perms.txt
# 用法（Termux）：sh export_perms.sh > perms.txt
# 输出仅包含包名与已授予权限，不包含任何用户内容；文件留在本机，由用户自行粘贴给数镜。

for pkg in $(pm list packages -3 | sed 's/package://'); do
  perms=$(dumpsys package "$pkg" 2>/dev/null | grep -E 'android\.permission\.(READ_CONTACTS|ACCESS_FINE_LOCATION|RECORD_AUDIO|CAMERA|READ_EXTERNAL_STORAGE|READ_PHONE_STATE|READ_SMS)' \
        | grep -v 'REQUESTED' | sed 's/.*android.permission.//; s/[: ].*//' | sort -u | tr '\n' ',')
  # 包名 → 常见应用名映射（可自行补充）
  case "$pkg" in
    com.sankuai.meituan*) name="美团";;
    com.tencent.mm)       name="微信";;
    com.taobao.taobao)    name="淘宝";;
    com.eg.android.AlipayGphone) name="支付宝";;
    com.ss.android.ugc.aweme)    name="抖音";;
    *) name="$pkg";;
  esac
  [ -n "$perms" ] && echo "$name|$perms"
done
