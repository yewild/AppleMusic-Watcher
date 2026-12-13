# AppleMusic-Watcher

监听指定歌曲是否在 Apple Music 上架，约每三天检查一次（北京时间 20:00 左右），上架后通过 Telegram 机器人通知。

- `check_apple_music.py`：检查脚本
- `songs.json`：监听清单，`notified` 表示已通知过
- `.github/workflows/check-apple-music.yml`：定时任务，也可手动运行

加歌、删歌、查清单等聊天指令由单独的 Cloudflare Worker（`apple-music-bot`）处理，代码不在本仓库。
