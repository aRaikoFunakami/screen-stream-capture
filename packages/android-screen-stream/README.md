# android-screen-stream

Android デバイスの画面をリアルタイムでストリーミングする Python ライブラリ

## 特徴

- 🚀 低遅延 H.264 ストリーミング
- 📱 複数デバイス同時対応
- 🔧 解像度・FPS・ビットレート設定可能
- 🔌 マルチキャスト対応（複数クライアントへの同時配信）

## 前提条件

- Python 3.11+
- adb (Android Debug Bridge)
- scrcpy-server.jar

## インストール

```bash
# editable install
uv add --editable /path/to/packages/android-screen-stream
```

## 使い方

### 低レベルクライアント

```python
from android_screen_stream import ScrcpyClient, StreamConfig

config = StreamConfig(max_size=1080, max_fps=60, bit_rate=8_000_000)

async with ScrcpyClient("emulator-5554", server_jar="path/to/scrcpy-server.jar", config=config) as client:
    async for chunk in client.stream():
        # raw H.264 データを処理
        process(chunk)
```

### セッション管理（マルチキャスト）

```python
from android_screen_stream import StreamSession, StreamConfig

session = StreamSession(
    "emulator-5554",
    server_jar="path/to/scrcpy-server.jar",
    config=StreamConfig.balanced(),
)
await session.start()

# 購読（複数クライアントが同時に購読可能）
async for chunk in session.subscribe():
    await websocket.send_bytes(chunk)

# 設定の動的変更
await session.update_config(StreamConfig.high_quality())

# 停止
await session.stop()
```

### StreamManager（全デバイス管理）

```python
from android_screen_stream import StreamManager, StreamConfig

manager = StreamManager(
    server_jar="path/to/scrcpy-server.jar",
    default_config=StreamConfig.balanced(),
)

# セッション取得または作成
session = await manager.get_or_create("emulator-5554")

# 購読
async for chunk in session.subscribe():
    await websocket.send_bytes(chunk)

# 全停止
await manager.stop_all()
```

## StreamConfig プリセット

| プリセット | 解像度 | FPS | ビットレート |
|-----------|--------|-----|-------------|
| `StreamConfig()` | 720p | 30 | 2Mbps |
| `StreamConfig.low_bandwidth()` | 720p | 15 | 1Mbps |
| `StreamConfig.balanced()` | 1080p | 30 | 4Mbps |
| `StreamConfig.high_quality()` | 1080p | 60 | 8Mbps |

## API リファレンス

### StreamConfig

```python
@dataclass
class StreamConfig:
    max_size: int = 720          # 短辺の最大ピクセル数
    max_fps: int = 30            # 最大フレームレート
    bit_rate: int = 2_000_000    # ビットレート (bps)
    video_codec: str = "h264"    # "h264", "h265", "av1"
```

### ScrcpyClient

```python
class ScrcpyClient:
    def __init__(self, serial: str, server_jar: str, config: StreamConfig = None): ...
    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def stream(self) -> AsyncIterator[bytes]: ...
    
    # コンテキストマネージャ対応
    async def __aenter__(self) -> ScrcpyClient: ...
    async def __aexit__(self, ...): ...
```

### StreamSession

```python
class StreamSession:
    def __init__(self, serial: str, server_jar: str, config: StreamConfig = None): ...
    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def subscribe(self) -> AsyncIterator[bytes]: ...
    async def update_config(self, config: StreamConfig) -> None: ...
    async def restart(self) -> None: ...             # 購読者を残して scrcpy-server だけを入れ替える
    async def restart_if_stalled(self) -> bool: ...  # 60 秒以上映像を受けていなければ restart() する
    async def wait_for_data(self) -> None: ...       # 今の scrcpy-server から最初の映像を受けるまで待つ
    
    @property
    def is_running(self) -> bool: ...                # 入れ替え中も True
    @property
    def is_stalled(self) -> bool: ...
    @property
    def subscriber_count(self) -> int: ...
```

## ScrcpyControlClient（端末の操作）

配信とは別の scrcpy-server を `video=false`・`control=true`・固有の scid で起動し、制御メッセージ（JSON）を scrcpy の制御プロトコルに変換して注入する。配信・録画と同時に使える。

```python
from android_screen_stream import ScrcpyControlClient

async with ScrcpyControlClient("emulator-5554", server_jar="vendor/scrcpy-server.jar") as ctl:
    await ctl.handle({"type": "pointer", "action": "down", "x": 0.5, "y": 0.5})
    await ctl.handle({"type": "pointer", "action": "up", "x": 0.5, "y": 0.5})
    await ctl.handle({"type": "text", "text": "日本語"})  # ASCII 以外は貼り付け→直後にクリップボードを空にする
```

- メッセージ: `pointer`（down/move/up, x, y）/ `wheel`（x, y, dy）/ `key`（Enter など）/ `text`（256 文字まで）。座標は 0..1。
- 画面サイズは `dumpsys window displays` の主ディスプレイ（mDisplayId=0）の `cur=` を、pointer の down と wheel のたびに読み直す。
- 入力した文字の内容はログに出さない。

## ライセンス

MIT
