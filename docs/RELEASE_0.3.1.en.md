# NekoriEmojy v0.3.1 | A more responsive library

This update focuses on everyday use with large libraries: opening the gallery, switching categories, importing, and organizing stickers. It also adds a lossless WebP option and fixes several issues with clicking and sending stickers as lists update.

## ✨ Lossless WebP for static stickers

Go to **Settings → Interaction → Sending → Static image send format** and choose **Original**, **GIF (compatibility)**, or **Lossless WebP**. Original skips conversion, GIF keeps the single-frame GIF option, and lossless WebP preserves color and transparency. This applies only to still images sent through the clipboard. Library originals are not changed, and existing animations keep their format. How an image is accepted and displayed depends on the receiving app.

## ⚡ Browse and organize

- Improved initial gallery loading and the work needed to open or revisit categories.
- In batch imports, stickers already added to the library can be browsed and used while the rest of the import and optional OCR run in the background.
- Reduced blocking when reordering, applying tags, or choosing a thumbnail frame. Viewing category tags no longer writes their order to the database.
- Cancelled, unchanged, or failed drops are no longer reported as completed. Added safeguards when removing entries or relinking images.

## 🔧 Sending, the quick panel, and background tasks

- Fixed cases where a list refresh could select the wrong sticker, clicks in the quick panel could be missed, or holding Enter could trigger extra sends. Improved clipboard handoff when sending different stickers in succession, including how the app distinguishes its own clipboard updates from an external copy.
- Updated quick-panel search, preview, and refresh behavior. Recent and Frequent track local use separately from whether a chat app receives the image.
- Improved feedback for duplicate imports, resuming interrupted imports or OCR, and backup failures. Refined idle and sleep-resume handling to reduce unnecessary checks and misleading diagnostics.

## 📦 Download and update

[Windows installer (recommended)](https://github.com/Nekori347/NekoriEmojy/releases/download/v0.3.1/NekoriEmojy-Setup-0.3.1.exe) · [Windows portable ZIP](https://github.com/Nekori347/NekoriEmojy/releases/download/v0.3.1/NekoriEmojy-0.3.1-Windows-Portable.zip) · [Source code](https://github.com/Nekori347/NekoriEmojy/releases/download/v0.3.1/NekoriEmojy-0.3.1-Source.zip) · [SHA-256 checksums](https://github.com/Nekori347/NekoriEmojy/releases/download/v0.3.1/SHA256SUMS.txt)

Check for updates in the app, or quit the old version from the system tray and run the new installer. Keep your existing library and settings; there is no need to import your stickers again. The old convert-to-GIF setting moves to **GIF (compatibility)** if it was on, or **Original** if it was off.

[Full GitHub release](https://github.com/Nekori347/NekoriEmojy/releases/tag/v0.3.1)
