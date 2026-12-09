# Screen Recorder

A simple Windows app that records any monitor in high quality at 60 fps, with computer sound and microphone.

- Click the monitor you want to record. The cards show a live preview, the monitor model, resolution and refresh rate.
- Press **Start recording**, or press **Ctrl+Alt+R** from any app. Press it again to stop.
- Recordings are saved as MP4 files in `Videos\Screen Recordings`. You can pick a different folder in the app.

## Starting it

Double-click **`Screen Recorder.bat`**.

To run it from a terminal instead:

```powershell
python screen_recorder.py
```

## Requirements

- Windows 10 (version 2004 or later) or Windows 11
- Python 3.10 or newer, with Pillow and numpy: `python -m pip install -r requirements.txt`
- FFmpeg 8.0 or newer, either on your PATH or placed at `ffmpeg\bin\ffmpeg.exe` next to the script. To install it: `winget install Gyan.FFmpeg`

## Settings

| Setting | Options |
|---|---|
| Quality | Good / High (default) / Maximum. All three look sharp; higher settings make bigger files. |
| Format | **H.264** plays everywhere. **HEVC** makes smaller files. **AV1** makes the smallest files. The list shows only the formats your graphics card can encode. |
| Frame rate | 60 or 30 fps |
| Computer sound | Records what you hear: the system audio from an output device. It uses Windows' default output unless you pick another device. On by default. |
| Microphone | Records a microphone, mixed into the same audio track. Off by default. |
| Record mouse cursor | on/off |
| Minimize while recording | Hides the app so it doesn't show up in your recording. Stop with Ctrl+Alt+R or from the taskbar. |

## How it works

- **Capture:** Windows Graphics Capture, through FFmpeg's `gfxcapture` source. It captures at the monitor's native resolution, including 4K.
- **Encoding:** done by the graphics card, so the CPU stays mostly free. On first launch the app checks which encoder works and remembers it in `settings.json`. It tries them in this order: NVIDIA NVENC, AMD AMF, Intel Quick Sync, then CPU (x264) as a fallback.
- **Crash safety:** two FFmpeg processes run during a recording. One captures and encodes, the other writes the MP4. This keeps the file intact if the capture process crashes when you stop. The MP4 is written in a fragmented form while recording, so even a power cut leaves a playable file. When you stop normally it becomes a regular MP4.
- **Audio:** captured directly from Windows (WASAPI), with no extra drivers or "Stereo Mix" needed. Every audio packet and every video frame is timestamped on the same system clock, so audio is placed exactly on the video's timeline. Silent stretches and slow sound-card clock drift therefore don't push it out of sync. Measured sync is within ±5 ms in tests. Audio is saved as AAC at 192 kbit/s.
- **Colors:** the file is tagged with the exact color conversion the encoder used, so colors play back correctly.

## Tips

- If you change graphics cards or update FFmpeg, the app checks the encoder again automatically. To force a new check, delete `settings.json`.
- If FFmpeg's capture crashes on stop (a known FFmpeg issue), the separate writer process still saves the recording.
- Windows only delivers a new frame when something on screen changes. On Stop, the app briefly flickers a 2×2-pixel spot in the monitor's corner so the recording can finish right away.
