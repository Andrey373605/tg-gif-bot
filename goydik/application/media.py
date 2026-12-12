"""Choose the output format and run blocking downloads and encoders off the event loop."""
import asyncio
import hashlib
from dataclasses import dataclass
from pathlib import Path

from goydik.application.ports import MediaProcessor


@dataclass(frozen=True)
class PreparedMedia:
    path: Path
    animation: bool


@dataclass
class MediaService:
    processor: MediaProcessor

    async def gif(self, source: Path, folder: Path) -> PreparedMedia:
        path = await asyncio.to_thread(self.processor.convert, source, folder, 2, 480, 10)
        return PreparedMedia(path, animation=True)

    async def from_link(self, url: str, folder: Path, *, as_gif=False, allow_image=False) -> PreparedMedia:
        if "://" not in url:
            url = "https://" + url
        source = await asyncio.to_thread(
            self.processor.download, url, folder, prefer_video=not as_gif,
            video_only=not (as_gif or allow_image),
        )
        if as_gif:
            name = hashlib.md5(url.encode()).hexdigest()[:8]
            source = source.rename(folder / f"gif_{name}{source.suffix}")
        if as_gif or self.processor.is_image(source):
            return await self.gif(source, folder)
        path = await asyncio.to_thread(self.processor.prepare_video, source)
        return PreparedMedia(path, animation=False)
